"""
Why a dataset lookup failed

Revision ID: v1_12_0
Revises: v1_11_0
Create Date: 2026-12-25 00:00:00.000000
"""

from alembic import op
import sqlalchemy as sa

revision = "v1_12_0"
down_revision = "v1_11_0"
branch_labels = None
depends_on = None

"""
`datasets.lookup_error` is the DID finder's message for a lookup that failed, shown on
the dataset page and used as the request's failure description
(temporal-migration-plan §8.2). The orchestrator writes it, and clears it when the
dataset is looked up again. Datasets that failed before this migration keep NULL: their
message is only in the logs.
"""


def upgrade():
    op.add_column("datasets", sa.Column("lookup_error", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("datasets", "lookup_error")
