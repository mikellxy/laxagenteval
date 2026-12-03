import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0002_add_experiment_item_report"
down_revision = "0001_create_experiment_tables"


def upgrade() -> None:
    schema = op.get_context().version_table_schema
    op.add_column("experiment_items", sa.Column("report", JSONB()), schema=schema)


def downgrade() -> None:
    schema = op.get_context().version_table_schema
    op.drop_column("experiment_items", "report", schema=schema)
