"""Last valid public retained snapshot (one row). prediction_history is not touched.

Downgrade drops only this table. Never use `alembic downgrade base` to undo it: that
also drops prediction_history. Runtime grants are an operator step (runbook):
GRANT SELECT, INSERT, UPDATE ON public.public_current_snapshot TO <runtime role>.
"""

import sqlalchemy as sa

from alembic import op

revision = "0002_public_current_snapshot"
down_revision = "0001_prediction_history"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "public_current_snapshot",
        sa.Column("slot", sa.SmallInteger(), primary_key=True, autoincrement=False),
        sa.Column("payload_version", sa.SmallInteger(), nullable=False),
        sa.Column("source_watermark", sa.DateTime(timezone=True), nullable=False),
        sa.Column("population_generated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "stored_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("model_version", sa.String(64), nullable=False),
        sa.Column("feature_contract_hash", sa.String(64), nullable=False),
        sa.Column("threshold", sa.Float(), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.CheckConstraint("slot = 1", name="ck_public_snapshot_slot"),
        sa.CheckConstraint("payload_version = 1", name="ck_public_snapshot_version"),
        sa.CheckConstraint("threshold > 0 AND threshold < 1", name="ck_public_snapshot_threshold"),
        sa.CheckConstraint("content_sha256 ~ '^[0-9a-f]{64}$'", name="ck_public_snapshot_digest"),
        sa.CheckConstraint("octet_length(payload) <= 262144", name="ck_public_snapshot_size"),
        schema="public",
    )


def downgrade():
    op.drop_table("public_current_snapshot", schema="public")
