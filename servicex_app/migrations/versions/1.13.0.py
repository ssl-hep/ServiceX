"""
Diagnoses of failed requests, and the chat about them

Revision ID: v1_13_0
Revises: v1_12_0
Create Date: 2026-12-26 00:00:00.000000
"""

from alembic import op
import sqlalchemy as sa

revision = "v1_13_0"
down_revision = "v1_12_0"
branch_labels = None
depends_on = None

"""
A user asks for a diagnosis of a failed request, and can then chat about it
(temporal-migration-plan §8). `diagnoses` has one row per diagnosed request, with what the
agent is told about the failure and which turn is running. `diagnosis_messages` is the
chat: the app writes the user's messages, the orchestrator the agent's replies.

Both go with their request. The foreign keys cascade so that a click that races with the
expiry sweep can't leave a diagnosis behind, or make the sweep fail.
"""


def upgrade():
    op.create_table(
        "diagnoses",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "request_id",
            sa.String(48),
            sa.ForeignKey("requests.request_id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("issue", sa.String(32), nullable=False),
        sa.Column("context", sa.JSON(), nullable=False),
        sa.Column("prompt_version", sa.String(64), nullable=True),
        sa.Column("turn", sa.Integer(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("turn_started_at", sa.DateTime(), nullable=True),
        sa.Column("viewed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "diagnosis_messages",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "diagnosis_id",
            sa.Integer(),
            sa.ForeignKey("diagnoses.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("turn", sa.Integer(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=True),
        sa.Column("tools", sa.JSON(), nullable=True),
        sa.Column("items", sa.JSON(), nullable=True),
        sa.Column("trace_id", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "diagnosis_id", "turn", "role", name="uix_diagnosis_messages_turn_role"
        ),
    )


def downgrade():
    op.drop_table("diagnosis_messages")
    op.drop_table("diagnoses")
