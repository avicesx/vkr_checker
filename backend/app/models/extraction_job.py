from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class ExtractionJob(Base):
    """Запись извлечения правил из методички и состояние фоновой задачи.

    Строка создаётся сразу в статусе ``queued``: API кладёт файл методички в
    хранилище, ставит задачу в RQ-очередь ``extractions`` и дальше только
    читает состояние. Тяжёлая работа (разбор методички, вызов Ollama) живёт в
    воркере, поэтому таблица хранит лишь путь к исходнику, выбранную модель,
    стадию, попытки и путь к готовому ``result.json``.

    ``status`` использует те же четыре состояния, что и проверка ВКР
    (``queued``, ``processing``, ``completed``, ``failed``), а русскую подпись
    для API даёт :func:`app.statuses.status_label`.
    """

    __tablename__ = "extraction_job"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    source_path: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    queued_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    #: Идентификатор извлечённого набора правил (как в ``upload_check.ruleset_id``).
    ruleset_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    rules_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    #: Путь к ``result.json`` внутри каталога извлечения.
    result_path: Mapped[str | None] = mapped_column(Text, nullable=True)
