"""
Generated code on a shared volume

Revision ID: v1_11_0
Revises: v1_10_0
Create Date: 2026-12-06 00:00:00.000000
"""

from alembic import op
import sqlalchemy as sa

revision = "v1_11_0"
down_revision = "v1_10_0"
branch_labels = None
depends_on = None

"""
The code generator now writes a request's transformer code to a shared volume, in a
directory named for the request, instead of the app putting it in a
`<request_id>-generated-source` ConfigMap (temporal-migration-plan §4.5).
`requests.generated_code_cm` becomes `generated_code_dir`: the directory relative to
the volume root. Rows from before keep their ConfigMap name.
"""


def upgrade():
    with op.batch_alter_table("requests") as batch_op:
        batch_op.alter_column(
            "generated_code_cm",
            new_column_name="generated_code_dir",
            existing_type=sa.String(length=128),
            existing_nullable=True,
        )


def downgrade():
    with op.batch_alter_table("requests") as batch_op:
        batch_op.alter_column(
            "generated_code_dir",
            new_column_name="generated_code_cm",
            existing_type=sa.String(length=128),
            existing_nullable=True,
        )
