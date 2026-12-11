"""extraction job table for guideline rule extraction

Извлечение правил из методички стало фоновой задачей RQ (очередь
``extractions``): API создаёт строку ``extraction_job`` в статусе ``queued``,
воркер переводит её в ``processing`` и затем в ``completed``/``failed``.
Таблица хранит исходный файл, выбранную модель, стадии, попытки, ошибку в
человеческом виде и путь к ``result.json``.

Revision ID: c9d4e8a72f10
Revises: b7e2d4c9f1a3
Create Date: 2026-12-11 14:20:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'c9d4e8a72f10'
down_revision: Union[str, Sequence[str], None] = 'b7e2d4c9f1a3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Создаёт таблицу extraction_job и индекс по статусу."""
    op.create_table(
        'extraction_job',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('status', sa.String(length=32), nullable=False),
        sa.Column('stage', sa.String(length=32), nullable=True),
        sa.Column('filename', sa.String(length=255), nullable=False),
        sa.Column('source_path', sa.Text(), nullable=False),
        sa.Column('model', sa.String(length=128), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('queued_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            'attempts', sa.Integer(), server_default=sa.text('0'), nullable=False
        ),
        sa.Column('error_code', sa.String(length=64), nullable=True),
        sa.Column('error_message', sa.Text(), nullable=True),
        sa.Column('ruleset_id', sa.String(length=64), nullable=True),
        sa.Column(
            'rules_count', sa.Integer(), server_default=sa.text('0'), nullable=False
        ),
        sa.Column('result_path', sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(
        op.f('ix_extraction_job_status'),
        'extraction_job',
        ['status'],
        unique=False,
    )


def downgrade() -> None:
    """Удаляет таблицу extraction_job."""
    op.drop_index(op.f('ix_extraction_job_status'), table_name='extraction_job')
    op.drop_table('extraction_job')
