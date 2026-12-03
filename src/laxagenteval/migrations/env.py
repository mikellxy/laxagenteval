from pathlib import Path

import psycopg
from alembic import context
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool
from sqlalchemy.schema import CreateSchema

from laxagenteval.config import DEFAULT_CONFIG, load_settings
from laxagenteval.database import EXPERIMENT_SCHEMA

schema = context.config.attributes.get("schema", EXPERIMENT_SCHEMA)
conninfo = context.config.attributes.get("conninfo")
if conninfo is None:
    args = context.get_x_argument(as_dictionary=True)
    conninfo = load_settings(Path(args.get("config", DEFAULT_CONFIG))).database.conninfo()

engine = create_engine(
    "postgresql+psycopg://", poolclass=NullPool,
    creator=lambda: psycopg.connect(conninfo, connect_timeout=10),
)
with engine.begin() as connection:
    connection.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:migration_key))"),
        {"migration_key": f"{schema}:alembic"},
    )
    connection.execute(CreateSchema(schema, if_not_exists=True))
    connection.execute(text("SELECT set_config('search_path', quote_ident(:schema), true)"), {"schema": schema})
    context.configure(connection=connection, version_table_schema=schema)
    with context.begin_transaction():
        context.run_migrations()
