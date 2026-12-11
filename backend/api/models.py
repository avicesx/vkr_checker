from enum import Enum
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class CheckStatus(str, Enum):
    """состояния проверки, доступные через API статуса"""

    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


class CheckResponse(BaseModel):
    """данные проверки, её текущий статус и результат обработки"""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "id": "c1be2bc2-3f3a-42b6-b7ca-33bd47011af0",
                    "status": "queued",
                    "status_label": "в очереди",
                    "created_at": "2026-11-06T07:00:00Z",
                    "stage": None,
                    "attempts": 0,
                    "total_findings": 0,
                    "error_count": 0,
                    "warning_count": 0,
                    "advice_count": 0,
                    "unchecked_count": 0,
                    "result_available": False,
                    "error_code": None,
                    "error_message": None,
                    "error_next_step": None,
                    "queued_at": "2026-11-06T07:00:00Z",
                    "started_at": None,
                    "finished_at": None,
                }
            ]
        }
    )

    id: UUID = Field(description="Уникальный идентификатор проверки")
    status: CheckStatus = Field(
        description=(
            "Текущее состояние. После загрузки задаётся queued; значения processing, "
            "completed и failed выставляет фоновый обработчик."
        )
    )
    status_label: str = Field(
        description=(
            "Русская подпись статуса для показа пользователю: «в очереди», "
            "«в работе», «готово» или «ошибка»."
        )
    )
    created_at: datetime = Field(description="Время создания проверки в UTC")

    stage: str | None = Field(
        default=None,
        description=(
            "Текущий этап пайплайна: parse, rules, report или annotation. "
            "Заполняется воркером по ходу обработки."
        ),
    )
    attempts: int | None = Field(
        default=None, description="Сколько попыток обработки уже было у проверки"
    )
    total_findings: int | None = Field(
        default=None, description="Всего находок, сохранённых по проверке"
    )
    error_count: int | None = Field(
        default=None, description="Находки уровня error"
    )
    warning_count: int | None = Field(
        default=None, description="Находки уровня warning"
    )
    advice_count: int | None = Field(
        default=None, description="Находки уровня advice"
    )
    unchecked_count: int | None = Field(
        default=None, description="Фрагменты, которые не удалось проверить"
    )
    result_available: bool | None = Field(
        default=None,
        description="True, когда отчёт и размеченный документ готовы к скачиванию",
    )
    error_code: str | None = Field(
        default=None, description="Машиночитаемый код ошибки обработки"
    )
    error_message: str | None = Field(
        default=None, description="Понятный пользователю текст ошибки обработки"
    )
    error_next_step: str | None = Field(
        default=None,
        description=(
            "Что пользователю сделать дальше при этой ошибке. Заполняется по "
            "коду ошибки из каталога app.errors."
        ),
    )
    queued_at: datetime | None = Field(
        default=None, description="Время постановки проверки в очередь в UTC"
    )
    started_at: datetime | None = Field(
        default=None, description="Время начала обработки воркером в UTC"
    )
    finished_at: datetime | None = Field(
        default=None, description="Время завершения обработки в UTC"
    )


class FindingResponse(BaseModel):
    """одна находка движка правил в рамках проверки"""

    id: int = Field(description="Уникальный идентификатор находки")
    check_id: UUID = Field(description="Проверка, к которой относится находка")
    rule_key: str = Field(description="Ключ правила, породившего находку")
    code: str = Field(description="Код находки, например 1.1 или GOST-2.1")
    kind: str = Field(description="Вид находки: нарушение, предупреждение или совет")
    severity: str | None = Field(default=None, description="Уровень важности находки")
    evidence: str = Field(description="На основании чего находка построена")
    confidence: float | None = Field(
        default=None, description="Уверенность в находке от 0 до 1"
    )
    message: str = Field(description="Готовое сообщение для пользователя")
    expected_text: str | None = Field(
        default=None, description="Текст, который требовался по методичке"
    )
    found_text: str | None = Field(
        default=None, description="Фактический текст в работе"
    )
    block_id: str | None = Field(
        default=None, description="Идентификатор блока документа, где нашлась проблема"
    )
    container_type: str | None = Field(
        default=None, description="Тип контейнера блока: параграф, таблица, список"
    )
    page_start: int | None = Field(
        default=None, description="Первая страница фрагмента"
    )
    page_end: int | None = Field(default=None, description="Последняя страница фрагмента")
    section: str | None = Field(
        default=None, description="Раздел работы, к которому относится находка"
    )
    char_start: int | None = Field(
        default=None, description="Начало фрагмента в тексте документа"
    )
    char_end: int | None = Field(
        default=None, description="Конец фрагмента в тексте документа"
    )
    snippet: str | None = Field(
        default=None, description="Короткий фрагмент текста вокруг находки"
    )
    position: int = Field(
        description="Порядковый номер находки в отчёте, задаёт порядок выдачи"
    )
    created_at: datetime = Field(description="Время сохранения находки в UTC")


class ErrorResponse(BaseModel):
    """описание ошибки, возвращаемой эндпоинтом"""

    detail: str = Field(description="Текстовое описание ошибки")
