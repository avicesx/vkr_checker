"""check queue columns and finding table

Добавляет к upload_check колонки очереди и результата проверки, а также
таблицу finding для сохранённых находок движка правил.
check_id в finding — строка, потому что upload_check.id в baseline-схеме
объявлен как VARCHAR(36): PostgreSQL не разрешает FK uuid -> varchar.

Revision ID: 7c4a9e1b2d30
Revises: 95f6b91fcc64
Create Date: 2026-11-29 23:55:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '7c4a9e1b2d30'
down_revision: Union[str, Sequence[str], None] = '95f6b91fcc64'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('upload_check', sa.Column('queued_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('upload_check', sa.Column('started_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('upload_check', sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('upload_check', sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('upload_check', sa.Column('error_code', sa.String(length=64), nullable=True))
    op.add_column('upload_check', sa.Column('error_message', sa.Text(), nullable=True))
    op.add_column('upload_check', sa.Column('stage', sa.String(length=32), nullable=True))
    op.add_column('upload_check', sa.Column('report_path', sa.Text(), nullable=True))
    op.add_column('upload_check', sa.Column('annotated_path', sa.Text(), nullable=True))
    op.add_column('upload_check', sa.Column('parse_mode', sa.String(length=32), nullable=True))
    op.add_column('upload_check', sa.Column('ruleset_id', sa.String(length=64), nullable=True))
    op.add_column('upload_check', sa.Column('attempts', sa.Integer(), server_default='0', nullable=False))
    op.add_column('upload_check', sa.Column('total_findings', sa.Integer(), server_default='0', nullable=False))
    op.add_column('upload_check', sa.Column('error_count', sa.Integer(), server_default='0', nullable=False))
    op.add_column('upload_check', sa.Column('warning_count', sa.Integer(), server_default='0', nullable=False))
    op.add_column('upload_check', sa.Column('advice_count', sa.Integer(), server_default='0', nullable=False))
    op.add_column('upload_check', sa.Column('unchecked_count', sa.Integer(), server_default='0', nullable=False))
    op.create_table('finding',
    sa.Column('id', sa.BigInteger(), nullable=False),
    sa.Column('check_id', sa.String(length=36), nullable=False),
    sa.Column('rule_key', sa.Text(), nullable=False),
    sa.Column('code', sa.Text(), nullable=False),
    sa.Column('kind', sa.Text(), nullable=False),
    sa.Column('severity', sa.Text(), nullable=True),
    sa.Column('evidence', sa.Text(), nullable=False),
    sa.Column('confidence', sa.Numeric(), nullable=True),
    sa.Column('message', sa.Text(), nullable=False),
    sa.Column('expected_text', sa.Text(), nullable=True),
    sa.Column('found_text', sa.Text(), nullable=True),
    sa.Column('block_id', sa.Text(), nullable=True),
    sa.Column('container_type', sa.Text(), nullable=True),
    sa.Column('page_start', sa.Integer(), nullable=True),
    sa.Column('page_end', sa.Integer(), nullable=True),
    sa.Column('section', sa.Text(), nullable=True),
    sa.Column('char_start', sa.Integer(), nullable=True),
    sa.Column('char_end', sa.Integer(), nullable=True),
    sa.Column('snippet', sa.Text(), nullable=True),
    sa.Column('position', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['check_id'], ['upload_check.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_finding_check_id'), 'finding', ['check_id'], unique=False)
    op.create_index('ix_finding_check_id_kind', 'finding', ['check_id', 'kind'], unique=False)
    op.create_index(op.f('ix_finding_code'), 'finding', ['code'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f('ix_finding_code'), table_name='finding')
    op.drop_index('ix_finding_check_id_kind', table_name='finding')
    op.drop_index(op.f('ix_finding_check_id'), table_name='finding')
    op.drop_table('finding')
    op.drop_column('upload_check', 'unchecked_count')
    op.drop_column('upload_check', 'advice_count')
    op.drop_column('upload_check', 'warning_count')
    op.drop_column('upload_check', 'error_count')
    op.drop_column('upload_check', 'total_findings')
    op.drop_column('upload_check', 'attempts')
    op.drop_column('upload_check', 'ruleset_id')
    op.drop_column('upload_check', 'parse_mode')
    op.drop_column('upload_check', 'annotated_path')
    op.drop_column('upload_check', 'report_path')
    op.drop_column('upload_check', 'stage')
    op.drop_column('upload_check', 'error_message')
    op.drop_column('upload_check', 'error_code')
    op.drop_column('upload_check', 'next_attempt_at')
    op.drop_column('upload_check', 'finished_at')
    op.drop_column('upload_check', 'started_at')
    op.drop_column('upload_check', 'queued_at')
