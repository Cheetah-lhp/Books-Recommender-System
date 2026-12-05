"""rename session_events.event_type values: view -> weak, buy -> strong

Revision ID: 006_session_event_weak_strong
Revises: 005_session_events
Create Date: 2026-12-03
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "006_session_event_weak_strong"
down_revision: Union[str, None] = "005_session_events"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _remap(bind, old: str, new: str) -> None:
    bind.execute(
        sa.text("UPDATE session_events SET event_type = :new WHERE event_type = :old"),
        {"new": new, "old": old},
    )


def upgrade() -> None:
    bind = op.get_bind()
    if "session_events" not in set(sa.inspect(bind).get_table_names()):
        return
    _remap(bind, "view", "weak")
    _remap(bind, "buy", "strong")
    # SQLite cannot ALTER COLUMN server defaults; production MySQL can.
    if bind.dialect.name != "sqlite":
        op.alter_column(
            "session_events",
            "event_type",
            existing_type=sa.String(8),
            existing_nullable=False,
            server_default="weak",
        )


def downgrade() -> None:
    bind = op.get_bind()
    if "session_events" not in set(sa.inspect(bind).get_table_names()):
        return
    _remap(bind, "weak", "view")
    _remap(bind, "strong", "buy")
    if bind.dialect.name != "sqlite":
        op.alter_column(
            "session_events",
            "event_type",
            existing_type=sa.String(8),
            existing_nullable=False,
            server_default="view",
        )
