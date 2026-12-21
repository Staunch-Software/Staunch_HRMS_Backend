from contextlib import nullcontext
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from app.core import tenancy
from app.core.config import settings
from app.models import Base  # imports every model module, registering metadata

config = context.config
# Multi mode: `alembic -x tenant=<customer code> upgrade head` migrates one
# customer's database, with that customer's encryption keys in context.
_tenant_slug = context.get_x_argument(as_dictionary=True).get("tenant")

if _tenant_slug:
    _tenant = tenancy.get_tenant(_tenant_slug)
    _tenant_scope = tenancy.use_tenant(_tenant)
    config.set_main_option("sqlalchemy.url", _tenant.database_url.replace("%", "%%"))
else:
    if tenancy.is_multi_tenant():
        raise SystemExit(
            "TENANCY_MODE=multi: name the customer, e.g. alembic -x tenant=acme upgrade head"
        )
    _tenant_scope = nullcontext()
    config.set_main_option(
        "sqlalchemy.url",
        settings.DATABASE_URL.replace("%", "%%"),
    )
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


with _tenant_scope:
    if context.is_offline_mode():
        run_migrations_offline()
    else:
        run_migrations_online()
