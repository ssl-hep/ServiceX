"""
Diagnoses that users started, for the limit per hour

Revision ID: v1_14_0
Revises: v1_13_0
Create Date: 2026-12-26 12:00:00.000000
"""

from alembic import op
import sqlalchemy as sa

revision = "v1_14_0"
down_revision = "v1_13_0"
branch_labels = None
depends_on = None

"""
Each diagnosis and each retry costs calls to a language model, so a user may only start so
many per hour (temporal-migration-plan §8.6). Only the app uses this table. It is separate
from `diagnoses` because those rows go when a user deletes the request.
"""


def upgrade():
    op.create_table(
        "diagnosis_starts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("started_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_diagnosis_starts_user_started",
        "diagnosis_starts",
        ["user_id", "started_at"],
    )


def downgrade():
    op.drop_table("diagnosis_starts")
