"""drop duplicate finding check_id index

Удаляет одиночный индекс ``ix_finding_check_id``: его префикс полностью
покрывается композитным индексом ``ix_finding_check_id_kind``.

Revision ID: 9f3c1d7b5a20
Revises: 7c4a9e1b2d30
Create Date: 2026-11-30 01:10:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = '9f3c1d7b5a20'
down_revision: Union[str, Sequence[str], None] = '7c4a9e1b2d30'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Удаляет индекс, дублирующий префикс композитного."""
    op.drop_index('ix_finding_check_id', table_name='finding')


def downgrade() -> None:
    """Возвращает одиночный индекс для отката ревизии."""
    op.create_index(
        'ix_finding_check_id', 'finding', ['check_id'], unique=False
    )
