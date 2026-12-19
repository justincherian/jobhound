"""domain_state.cooldown_until (cross-process backoff)

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-19 08:30:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0002'
down_revision: Union[str, Sequence[str], None] = '0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('domain_state', schema=None) as batch_op:
        batch_op.add_column(sa.Column('cooldown_until', sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('domain_state', schema=None) as batch_op:
        batch_op.drop_column('cooldown_until')
