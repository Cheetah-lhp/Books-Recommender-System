"""Catalog secondary indexes for the full Goodreads schema

The catalog tables (books, genres, book_authors_map, reviews) are loaded by
``scripts/load_parquet_to_cloud.py`` and are NOT managed by SQLAlchemy, so they
have no secondary indexes. This revision creates the indexes the book repository
actually needs. It is a no-op when a table does not exist (legacy app-only DB).

Revision ID: 007_catalog_indexes
Revises: 006_session_event_weak_strong
Create Date: 2026-12-04
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "007_catalog_indexes"
down_revision: Union[str, None] = "006_session_event_weak_strong"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# (table, index_name, column_sql)
_INDEXES = [
    ("book_authors_map", "idx_bam_book", "book_id"),
    ("book_authors_map", "idx_bam_author", "author_id"),
    ("genres", "idx_genres_book_votes", "book_id, votes"),
    ("reviews", "idx_reviews_book_date", "book_id, date_added"),
    ("books", "idx_books_title", "title(191)"),
    ("books", "idx_books_lang_rc", "language_code, ratings_count"),
]


def _ensure_index(bind, table: str, name: str, columns_sql: str) -> None:
    existing = {idx["name"] for idx in sa.inspect(bind).get_indexes(table)}
    if name not in existing:
        op.execute(f"CREATE INDEX {name} ON {table} ({columns_sql})")


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "mysql":
        return  # SQLite/tests build their own schema; catalog indexes are MySQL-only
    tables = set(sa.inspect(bind).get_table_names())
    for table, name, columns in _INDEXES:
        if table in tables:
            _ensure_index(bind, table, name, columns)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "mysql":
        return
    tables = set(sa.inspect(bind).get_table_names())
    for table, name, _columns in _INDEXES:
        if table not in tables:
            continue
        existing = {idx["name"] for idx in sa.inspect(bind).get_indexes(table)}
        if name in existing:
            op.execute(f"DROP INDEX {name} ON {table}")
