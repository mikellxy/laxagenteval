from alembic import command
from alembic.config import Config

EXPERIMENT_SCHEMA = "laxagenteval"
MIGRATIONS = "laxagenteval:migrations"


def upgrade_database(conninfo: str, schema: str) -> None:
    config = Config()
    config.set_main_option("script_location", MIGRATIONS)
    config.attributes.update(conninfo=conninfo, schema=schema)
    command.upgrade(config, "head")
