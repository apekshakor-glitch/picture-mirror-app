"""Add revoked_sessions and used_google_tokens tables for persistent multi-task security state."""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "004_persistent_security_state"
down_revision: Union[str, None] = "003_widen_app_settings_key"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    existing_tables = sa.inspect(bind).get_table_names()

    if "revoked_sessions" not in existing_tables:
        op.create_table(
            "revoked_sessions",
            sa.Column("jti", sa.String(length=128), primary_key=True, nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column(
                "revoked_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )
        op.create_index("ix_revoked_sessions_expires_at", "revoked_sessions", ["expires_at"])

    if "used_google_tokens" not in existing_tables:
        op.create_table(
            "used_google_tokens",
            sa.Column("token_hash", sa.String(length=64), primary_key=True, nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column(
                "used_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )
        op.create_index("ix_used_google_tokens_expires_at", "used_google_tokens", ["expires_at"])


def downgrade() -> None:
    bind = op.get_bind()
    existing_tables = sa.inspect(bind).get_table_names()

    if "used_google_tokens" in existing_tables:
        op.drop_index("ix_used_google_tokens_expires_at", table_name="used_google_tokens")
        op.drop_table("used_google_tokens")

    if "revoked_sessions" in existing_tables:
        op.drop_index("ix_revoked_sessions_expires_at", table_name="revoked_sessions")
        op.drop_table("revoked_sessions")
