"""M2: the two new reports are added to Roles & Permissions, and roles that could see
Turnaround Times / Service Level can see them."""
import importlib.util
from datetime import datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

VERSIONS = Path(__file__).resolve().parents[1] / "alembic/versions"


def _load(filename):
    spec = importlib.util.spec_from_file_location(filename[:-3], VERSIONS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


time_in_stage = _load("20261226_120000_add_time_in_stage_report_permission.py")
sla_delays = _load("20261226_120100_add_sla_delays_report_permission.py")

OFFICE, SHOP, OWNER = 1, 2, 3
READ, WRITE = 10, 11


@pytest.fixture
def connection():
    engine = sa.create_engine("sqlite://")

    @sa.event.listens_for(engine, "connect")
    def _add_now(dbapi_connection, _record):
        dbapi_connection.create_function("NOW", 0, lambda: datetime(2026, 12, 26).isoformat(sep=" "))

    with engine.connect() as bind:
        bind.execute(sa.text(
            "CREATE TABLE action_menus (id INTEGER PRIMARY KEY, name TEXT, code TEXT, created_at TEXT, updated_at TEXT)"
        ))
        bind.execute(sa.text(
            "CREATE TABLE role_permissions (id INTEGER PRIMARY KEY, permission_id INTEGER, role_id INTEGER, "
            "action_menu_id INTEGER, created_at TEXT, updated_at TEXT)"
        ))
        bind.execute(sa.text(
            "INSERT INTO action_menus (id, name, code) VALUES "
            "(1, 'Turnaround Times', 'turnaround_times'), (2, 'Service Level', 'service_level'), (3, 'Jobs', 'jobs')"
        ))
        bind.execute(sa.text(
            "INSERT INTO role_permissions (permission_id, role_id, action_menu_id) VALUES "
            f"({READ}, {OFFICE}, 1), ({READ}, {OWNER}, 1), ({WRITE}, {OWNER}, 2), ({READ}, {SHOP}, 3)"
        ))
        with Operations.context(MigrationContext.configure(bind)):
            yield bind
    engine.dispose()


def _grants(connection, code):
    return sorted(connection.execute(sa.text(
        "SELECT rp.role_id, rp.permission_id FROM role_permissions rp "
        "JOIN action_menus m ON m.id = rp.action_menu_id WHERE m.code = :code"
    ), {"code": code}).all())


def test_upgrade_adds_both_reports_and_copies_access(connection):
    time_in_stage.upgrade()
    sla_delays.upgrade()
    assert connection.execute(sa.text(
        "SELECT name, code FROM action_menus WHERE code IN ('time_in_stage', 'sla_delays') ORDER BY code"
    )).all() == [("SLA Delays", "sla_delays"), ("Time in Stage", "time_in_stage")]
    assert _grants(connection, "time_in_stage") == [(OFFICE, READ), (OWNER, READ)]  # as Turnaround Times
    assert _grants(connection, "sla_delays") == [(OWNER, WRITE)]                    # as Service Level


def test_upgrade_can_run_twice(connection):
    for _ in range(2):
        time_in_stage.upgrade()
        sla_delays.upgrade()
    assert connection.execute(sa.text(
        "SELECT COUNT(*) FROM action_menus WHERE code IN ('time_in_stage', 'sla_delays')"
    )).scalar_one() == 2
    assert _grants(connection, "time_in_stage") == [(OFFICE, READ), (OWNER, READ)]


def test_downgrade_removes_only_what_was_added(connection):
    before = connection.execute(sa.text("SELECT COUNT(*) FROM role_permissions")).scalar_one()
    time_in_stage.upgrade()
    sla_delays.upgrade()
    sla_delays.downgrade()
    time_in_stage.downgrade()
    assert connection.execute(sa.text("SELECT COUNT(*) FROM role_permissions")).scalar_one() == before
    assert connection.execute(sa.text("SELECT code FROM action_menus ORDER BY id")).scalars().all() == [
        "turnaround_times", "service_level", "jobs",
    ]


def test_the_two_migrations_follow_the_current_head():
    # Re-linked at merge: user_preferences (20261226_110000) comes first.
    assert time_in_stage.down_revision == "20261226_110000"
    assert sla_delays.down_revision == time_in_stage.revision == "20261226_120000"
    assert sla_delays.revision == "20261226_120100"
