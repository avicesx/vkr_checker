"""normalize legacy uploaded status to queued

До перехода на очередь проверок загруженный файл хранился в статусе
``uploaded``. Состояние убрано: POST сразу создаёт проверку в ``queued``.
Здесь существующие строки переводятся в ``queued``, чтобы API и фильтры
списка видели только четыре статуса: queued, processing, completed, failed.

Фронтенд и чтение (``app.statuses.normalize_status``) всё равно терпимы к
устаревшему значению — миграция нужна, чтобы данные в БД совпадали с API.

Revision ID: b7e2d4c9f1a3
Revises: a1f4c7d92b60
Create Date: 2026-12-11 09:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'b7e2d4c9f1a3'
down_revision: Union[str, Sequence[str], None] = 'a1f4c7d92b60'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


#: Устаревший статус загрузки и его замена.
_LEGACY_STATUS = 'uploaded'
_NEW_STATUS = 'queued'


def upgrade() -> None:
    """Переводит существующие проверки из uploaded в queued.

    ``queued_at`` заполняется временем создания проверки, если его ещё нет:
    строка уже ждала обработки, поэтому момент создания — корректная нижняя
    оценка начала ожидания.
    """
    op.execute(
        sa.text(
            "UPDATE upload_check "
            "SET status = :new_status, "
            "    queued_at = COALESCE(queued_at, created_at) "
            "WHERE status = :legacy_status"
        ).bindparams(new_status=_NEW_STATUS, legacy_status=_LEGACY_STATUS)
    )


def downgrade() -> None:
    """Откат не возвращает uploaded: данные нормализованы намеренно.

    ``queued`` — допустимое состояние и для старой схемы (очередь в
    Postgres), поэтому обратное превращение только вернуло бы снятое
    состояние и потребовало бы угадывать, какие строки были ``uploaded``.
    """
    pass
