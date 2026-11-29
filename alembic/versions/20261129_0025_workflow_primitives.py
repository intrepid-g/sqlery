"""Add workflow primitives: sqlery_result_cache and sqlery_tag_lock.concurrency_limit (issue #54).

Mirrors Django migration 0044_workflow_primitives.

Revision ID: 20261129_0025
Revises: 20261126_0024
Create Date: 2026-11-29 05:10:00.000000
"""

import sqlalchemy as sa

from alembic import op

revision = "20261129_0025"
down_revision = "20261126_0024"
branch_labels = None
depends_on = None


def _has_table(name: str) -> bool:
    return name in sa.inspect(op.get_bind()).get_table_names()


def _has_column(table: str, col: str) -> bool:
    if not _has_table(table):
        return False
    return any(c["name"] == col for c in sa.inspect(op.get_bind()).get_columns(table))


def upgrade() -> None:
    if not _has_table("sqlery_tag_lock"):
        op.create_table(
            "sqlery_tag_lock",
            sa.Column("tag", sa.String(length=255), primary_key=True, nullable=False),
            sa.Column("concurrency_limit", sa.Integer(), nullable=True),
        )
    elif not _has_column("sqlery_tag_lock", "concurrency_limit"):
        op.add_column(
            "sqlery_tag_lock",
            sa.Column("concurrency_limit", sa.Integer(), nullable=True),
        )

    if not _has_table("sqlery_result_cache"):
        op.create_table(
            "sqlery_result_cache",
            sa.Column("cache_key", sa.String(length=255), primary_key=True, nullable=False),
            sa.Column("task_path", sa.String(length=500), nullable=False, server_default=""),
            sa.Column("output", sa.Text(), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index(
            "ix_sqlery_result_cache_expires_at",
            "sqlery_result_cache",
            ["expires_at"],
        )


def downgrade() -> None:
    if _has_table("sqlery_result_cache"):
        op.drop_table("sqlery_result_cache")
    if _has_column("sqlery_tag_lock", "concurrency_limit"):
        op.drop_column("sqlery_tag_lock", "concurrency_limit")
