"""amazon store tracking tables: browsing_history, orders, order_items, author_follows

Revision ID: 004_amazon_store_tracking
Revises: 003_rename_user_reviews
Create Date: 2026-11-28
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "004_amazon_store_tracking"
down_revision: Union[str, None] = "003_rename_user_reviews"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _ensure_index(bind, table_name: str, index_name: str, columns: list[str], unique: bool = False) -> None:
    existing_indexes = {idx["name"] for idx in sa.inspect(bind).get_indexes(table_name)}
    if index_name not in existing_indexes:
        op.create_index(index_name, table_name, columns, unique=unique)


def upgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())

    if "browsing_history" not in tables:
        op.create_table(
            "browsing_history",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.String(36), nullable=True),
            sa.Column("session_id", sa.String(64), nullable=True),
            sa.Column("book_id", sa.String(64), nullable=False),
            sa.Column("view_count", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("last_viewed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    _ensure_index(bind, "browsing_history", "ix_browsing_history_user_id", ["user_id"])
    _ensure_index(bind, "browsing_history", "ix_browsing_history_session_id", ["session_id"])
    _ensure_index(bind, "browsing_history", "ix_browsing_history_book_id", ["book_id"])
    _ensure_index(bind, "browsing_history", "ix_browsing_history_last_viewed_at", ["last_viewed_at"])
    _ensure_index(bind, "browsing_history", "ix_browsing_history_user_book", ["user_id", "book_id"])
    _ensure_index(bind, "browsing_history", "ix_browsing_history_session_book", ["session_id", "book_id"])

    if "orders" not in tables:
        op.create_table(
            "orders",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("status", sa.String(32), nullable=False, server_default="pending"),
            sa.Column("total_amount", sa.Float(), nullable=False),
            sa.Column("shipping_address", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    _ensure_index(bind, "orders", "ix_orders_user_id", ["user_id"])

    if "order_items" not in tables:
        op.create_table(
            "order_items",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("order_id", sa.String(64), sa.ForeignKey("orders.id", ondelete="CASCADE"), nullable=False),
            sa.Column("book_id", sa.String(64), nullable=False),
            sa.Column("format", sa.String(32), nullable=False, server_default="paperback"),
            sa.Column("quantity", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("price_at_purchase", sa.Float(), nullable=False),
        )
    _ensure_index(bind, "order_items", "ix_order_items_order_id", ["order_id"])
    _ensure_index(bind, "order_items", "ix_order_items_book_id", ["book_id"])

    if "author_follows" not in tables:
        op.create_table(
            "author_follows",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("author_name", sa.String(255), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("user_id", "author_name", name="uq_user_author_follow"),
        )
    _ensure_index(bind, "author_follows", "ix_author_follows_user_id", ["user_id"])
    _ensure_index(bind, "author_follows", "ix_author_follows_author_name", ["author_name"])


def downgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    for table_name in ("author_follows", "order_items", "orders", "browsing_history"):
        if table_name in tables:
            op.drop_table(table_name)
