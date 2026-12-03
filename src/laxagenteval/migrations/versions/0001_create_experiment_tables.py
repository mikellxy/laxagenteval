import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0001_create_experiment_tables"
down_revision = None


def upgrade() -> None:
    schema = op.get_context().version_table_schema
    op.create_table(
        "experiments",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("name", sa.Text()),
        sa.Column("description", sa.Text()),
        sa.Column("dataset_name", sa.Text(), nullable=False),
        sa.Column("dataset_version", sa.Text(), nullable=False),
        sa.Column("base_url", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="pending"),
        sa.Column("langfuse_runs", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        schema=schema,
    )
    op.create_table(
        "experiment_items",
        sa.Column("experiment_id", sa.Text(), sa.ForeignKey(f"{schema}.experiments.id"), primary_key=True),
        sa.Column("dataset_item_id", sa.Text(), primary_key=True),
        sa.Column("instance_id", sa.Text(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="pending"),
        sa.Column("stage", sa.Text(), nullable=False, server_default="pending"),
        sa.Column("round_no", sa.Integer()),
        sa.Column("scores", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("error", sa.Text()),
        sa.Column("error_code", sa.Text()),
        sa.Column("session_id", sa.BigInteger()),
        sa.Column("task_id", sa.BigInteger()),
        sa.Column("trace_id", sa.Text()),
        sa.Column("trace_url", sa.Text()),
        sa.Column("artifact_id", sa.Text()),
        sa.Column("started_at", sa.Text()),
        sa.Column("finished_at", sa.Text()),
        schema=schema,
    )


def downgrade() -> None:
    schema = op.get_context().version_table_schema
    op.drop_table("experiment_items", schema=schema)
    op.drop_table("experiments", schema=schema)
