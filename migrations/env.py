from alembic import context
from sqlalchemy import create_engine

from navigator.config import get_settings

url = context.config.get_main_option("sqlalchemy.url") or get_settings().database_url
engine = create_engine(url)
with engine.connect() as connection:
    context.configure(connection=connection, target_metadata=None)
    with context.begin_transaction():
        context.run_migrations()
