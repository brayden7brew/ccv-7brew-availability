"""Durable portal health checks and alert delivery history."""
from alembic import op
import sqlalchemy as sa
revision = 'r14_portal_health'
down_revision = 'q13_email_login_codes'
branch_labels = depends_on = None


def upgrade():
    op.create_table('portal_health_state',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('next_check', sa.DateTime(timezone=True), nullable=False),
        sa.Column('notified', sa.JSON(), nullable=False))
    op.create_table('portal_health_runs',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('created', sa.DateTime(timezone=True), nullable=False),
        sa.Column('issues', sa.JSON(), nullable=False),
        sa.Column('repairs', sa.JSON(), nullable=False),
        sa.Column('delivery', sa.String(30), nullable=False),
        sa.Column('last_error', sa.String(120), nullable=False))


def downgrade():
    op.drop_table('portal_health_runs')
    op.drop_table('portal_health_state')
