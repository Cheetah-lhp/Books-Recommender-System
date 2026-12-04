"""add preferred_languages to recommendation_profiles

Revision ID: 005_preferred_languages
Revises: 004_amazon_store_tracking
Create Date: 2026-12-04
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "005_preferred_languages"
down_revision: Union[str, None] = "004_amazon_store_tracking"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "recommendation_profiles" not in tables:
        return
    cols = {col["name"] for col in inspector.get_columns("recommendation_profiles")}
    if "preferred_languages" not in cols:
        op.add_column(
            "recommendation_profiles",
            sa.Column("preferred_languages", sa.JSON(), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "recommendation_profiles" not in tables:
        return
    cols = {col["name"] for col in inspector.get_columns("recommendation_profiles")}
    if "preferred_languages" in cols:
        op.drop_column("recommendation_profiles", "preferred_languages")
