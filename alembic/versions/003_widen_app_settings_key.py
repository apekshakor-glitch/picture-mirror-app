"""Widen app_settings.key from VARCHAR(64) to VARCHAR(128) for prefixed security keys."""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "003_widen_app_settings_key"
down_revision: Union[str, None] = "002_game_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        "app_settings",
        "key",
        existing_type=sa.String(length=64),
        type_=sa.String(length=128),
        existing_nullable=False,
    )


def downgrade() -> None:
    op.alter_column(
        "app_settings",
        "key",
        existing_type=sa.String(length=128),
        type_=sa.String(length=64),
        existing_nullable=False,
    )
