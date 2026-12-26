"""M7: the saved_reports migration adds its own table and menu, and takes them out again."""
import importlib.util
import os
from datetime import datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from src.app.custom_reports.models import SavedReport

PATH = Path(__file__).resolve().parents[1] / "alembic/versions/20261226_150000_create_saved_reports.py"
spec = importlib.util.spec_from_file_location("create_saved_reports", PATH)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


@pytest.fixture
def connection():
    engine = sa.create_engine("sqlite://")

    @sa.event.listens_for(engine, "connect")
    def _add_now(dbapi_connection, _record):
        dbapi_connection.create_function("NOW", 0, lambda: datetime(2026, 12, 26).isoformat(sep=" "))

    with engine.connect() as bind:
        for statement in (
            "CREATE TABLE users (id INTEGER PRIMARY KEY)",
            "CREATE TABLE action_menus (id INTEGER PRIMARY KEY, name TEXT, code TEXT, created_at TEXT, updated_at TEXT)",
            "CREATE TABLE role_permissions (id INTEGER PRIMARY KEY, role_id INTEGER, permission_id INTEGER, action_menu_id INTEGER)",
            "INSERT INTO action_menus (id, name, code) VALUES (1, 'Jobs', 'jobs')",
            "INSERT INTO role_permissions (role_id, permission_id, action_menu_id) VALUES (1, 1, 1)",
        ):
            bind.execute(sa.text(statement))
        with Operations.context(MigrationContext.configure(bind)):
            yield bind
    engine.dispose()


def test_upgrade_then_downgrade_leaves_everything_else_as_it_was(connection):
    menus, grants = sa.text("SELECT code FROM action_menus ORDER BY id"), sa.text("SELECT COUNT(*) FROM role_permissions")
    migration.upgrade()
    columns = {column["name"] for column in sa.inspect(connection).get_columns("saved_reports")}
    assert columns == {column.name for column in SavedReport.__table__.columns}
    assert connection.execute(menus).scalars().all() == ["jobs", "custom_reports"]
    assert connection.execute(grants).scalar() == 1  # no role is given access
    connection.execute(sa.text("INSERT INTO role_permissions (role_id, permission_id, action_menu_id) VALUES (1, 1, 2)"))

    migration.downgrade()
    assert not sa.inspect(connection).has_table("saved_reports")
    assert connection.execute(menus).scalars().all() == ["jobs"]
    assert connection.execute(grants).scalar() == 1


def test_it_is_the_only_migration_head():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    root = PATH.parents[2]
    config = Config()
    config.set_main_option("script_location", str(root / "alembic"))
    assert os.path.exists(root / "alembic" / "env.py")
    assert len(ScriptDirectory.from_config(config).get_heads()) == 1
