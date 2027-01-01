"""Add the starts and the alarms of the native engine (issue #97).

Two new tables and nothing else. Created only when absent: ``initialize()`` creates them too.
Mirrors the Django 0045_engine_watch migration.

Revision ID: 20261231_0026
Revises: 20261129_0025
Create Date: 2026-12-31 00:26:00.000000
"""

import sqlalchemy as sa

from alembic import op
from sqlery.tables import ENGINE_ALARM, ENGINE_RUN

revision = "20261231_0026"
down_revision = "20261129_0025"
branch_labels = None
depends_on = None

ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
OPEN = sa.text("ended_at IS NULL")


def _tables() -> list[str]:
    return sa.inspect(op.get_bind()).get_table_names()


def upgrade() -> None:
    present = _tables()
    if ENGINE_RUN not in present:
        op.create_table(
            ENGINE_RUN,
            sa.Column("id", ID, primary_key=True, autoincrement=True),
            sa.Column("node_id", sa.String(length=255), nullable=False),
            sa.Column("pid", sa.Integer(), nullable=False),
            sa.Column("process_start", sa.BigInteger(), nullable=True),
            sa.Column("pid_space", sa.String(length=40), nullable=False),
            sa.Column("queues", sa.JSON(), nullable=True),
            sa.Column("engine", sa.String(length=10), nullable=False),
            sa.Column("version", sa.String(length=100), nullable=False),
            sa.Column("reason", sa.String(), nullable=False),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("told_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("ended", sa.String(length=10), nullable=False),
            sa.Column("exit_code", sa.Integer(), nullable=True),
        )
        op.create_index("sqlery_engine_run_addr_idx", ENGINE_RUN, ["node_id", "pid"])
        op.create_index("sqlery_engine_run_ended_idx", ENGINE_RUN, ["ended_at"])
    if ENGINE_ALARM not in present:
        op.create_table(
            ENGINE_ALARM,
            sa.Column("id", ID, primary_key=True, autoincrement=True),
            sa.Column("kind", sa.String(length=30), nullable=False),
            sa.Column("key", sa.String(length=255), nullable=False),
            sa.Column("node_id", sa.String(length=255), nullable=False),
            sa.Column("details", sa.JSON(), nullable=True),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("sqlery_engine_alarm_ended_idx", ENGINE_ALARM, ["ended_at"])
        op.create_index(
            "sqlery_engine_alarm_open",
            ENGINE_ALARM,
            ["key"],
            unique=True,
            postgresql_where=OPEN,
            sqlite_where=OPEN,
        )


def downgrade() -> None:
    present = _tables()
    for name in (ENGINE_ALARM, ENGINE_RUN):
        if name in present:
            op.drop_table(name)
