"""add thesis pdf path

Добавляет необязательный путь к PDF-версии ВКР, которая загружается вместе
с DOCX/DOC/ODT для режима ``docx_pdf``.

Revision ID: a1f4c7d92b60
Revises: 9f3c1d7b5a20
Create Date: 2026-12-01 16:40:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'a1f4c7d92b60'
down_revision: Union[str, Sequence[str], None] = '9f3c1d7b5a20'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Добавляет необязательную колонку пути PDF-версии ВКР."""
    op.add_column(
        'upload_check',
        sa.Column('thesis_pdf_path', sa.String(length=1024), nullable=True),
    )


def downgrade() -> None:
    """Удаляет колонку пути PDF-версии ВКР."""
    op.drop_column('upload_check', 'thesis_pdf_path')
