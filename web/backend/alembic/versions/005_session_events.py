"""session_events: ordered view/buy event log for the session recommender

Revision ID: 005_session_events
Revises: 004_amazon_store_tracking
Create Date: 2026-12-03

If another migration (e.g. preferred languages) is merged first and takes ``005``, rename this
revision to the next free number and point ``down_revision`` at it; ``alembic heads`` must
always report a single head.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "005_session_events"
down_revision: Union[str, None] = "005_preferred_languages"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _ensure_index(bind, table_name: str, index_name: str, columns: list[str]) -> None:
    existing = {idx["name"] for idx in sa.inspect(bind).get_indexes(table_name)}
    if index_name not in existing:
        op.create_index(index_name, table_name, columns)


def upgrade() -> None:
    bind = op.get_bind()
    if "session_events" not in set(sa.inspect(bind).get_table_names()):
        op.create_table(
            "session_events",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.String(36), nullable=True),
            sa.Column("session_id", sa.String(64), nullable=True),
            sa.Column("book_id", sa.String(64), nullable=False),
            sa.Column("event_type", sa.String(8), nullable=False, server_default="view"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    _ensure_index(bind, "session_events", "ix_session_events_session_created", ["session_id", "created_at"])
    _ensure_index(bind, "session_events", "ix_session_events_user_created", ["user_id", "created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    if "session_events" in set(sa.inspect(bind).get_table_names()):
        op.drop_table("session_events")
