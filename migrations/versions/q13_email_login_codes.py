"""Short-lived, single-use WIW-email sign-in codes."""
from alembic import op
import sqlalchemy as sa
revision = 'q13_email_login_codes'
down_revision = 'p12_shift_watch'
branch_labels = depends_on = None


def upgrade():
    op.create_table('email_login_codes',
        sa.Column('digest', sa.String(64), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False, unique=True),
        sa.Column('account_id', sa.Integer(), nullable=False),
        sa.Column('email', sa.String(254), nullable=False),
        sa.Column('code_hash', sa.String(64), nullable=False),
        sa.Column('credential_version', sa.String(64), nullable=False),
        sa.Column('expires', sa.DateTime(timezone=True), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False))


def downgrade():
    op.drop_table('email_login_codes')
