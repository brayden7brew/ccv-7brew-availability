"""Durable opt-in supervisor shift monitoring, separate from employee notifications."""
from alembic import op
import sqlalchemy as sa
revision='p12_shift_watch'
down_revision='o11_login_history'
branch_labels=depends_on=None


def upgrade():
    op.create_table('shift_watch_state',
        sa.Column('account_id',sa.Integer(),primary_key=True),
        sa.Column('snapshot',sa.JSON(),nullable=False),
        sa.Column('checked_at',sa.DateTime(timezone=True),nullable=True),
        sa.Column('slot',sa.String(40),nullable=False),
        sa.Column('next_attempt',sa.DateTime(timezone=True),nullable=True),
        sa.Column('last_error',sa.String(160),nullable=False))
    op.create_table('shift_watch_alerts',
        sa.Column('id',sa.Integer(),primary_key=True),
        sa.Column('account_id',sa.Integer(),nullable=False),
        sa.Column('event_key',sa.String(64),nullable=False),
        sa.Column('recipient',sa.String(254),nullable=False),
        sa.Column('subject',sa.String(200),nullable=False),
        sa.Column('body',sa.Text(),nullable=False),
        sa.Column('status',sa.String(30),nullable=False),
        sa.Column('created',sa.DateTime(timezone=True),nullable=False),
        sa.Column('sent_at',sa.DateTime(timezone=True),nullable=True),
        sa.Column('last_error',sa.String(160),nullable=False),
        sa.UniqueConstraint('account_id','event_key','recipient'))
    op.create_index('ix_shift_watch_alerts_status','shift_watch_alerts',['status'])


def downgrade():
    op.drop_table('shift_watch_alerts')
    op.drop_table('shift_watch_state')
