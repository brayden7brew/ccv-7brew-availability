"""Precomputed When I Work absence groups for blackout dates."""
from alembic import op
import sqlalchemy as sa

revision = 's15_blackout_snapshot'
down_revision = 'r14_portal_health'
branch_labels = depends_on = None


def upgrade():
    op.add_column('time_off_blackouts', sa.Column('wiw_snapshot', sa.JSON(), nullable=True))


def downgrade():
    op.drop_column('time_off_blackouts', 'wiw_snapshot')
