"""Install Performance shows the hours and labor cost of every installer, whatever the filter."""
import json
import uuid
from datetime import date, datetime

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.app import main  # noqa: F401  (loads every model)
from src.app.database.installer_job_timer_session import InstallerJobTimerSession
from src.app.database.installer_rate_history import InstallerRateHistory
from src.app.database.user import User
from src.app.interface.generated_schemas import InstallCompletion
from src.app.routers.reports import get_owner_install_performance_report

pytestmark = pytest.mark.asyncio
DAY = date(2026, 12, 10)
AT = datetime(2026, 12, 10, 10)
INSTALLERS = {1: ("Ana", 20.0, 2), 2: ("Ben", 30.0, 5), 3: ("Cy", 40.0, 1)}  # name, rate, hours


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    tables = [model.__table__ for model in (User, InstallCompletion, InstallerJobTimerSession, InstallerRateHistory)]
    async with engine.begin() as connection:
        for table in tables:
            await connection.run_sync(lambda sync, table=table: table.create(sync))
        for key, (name, rate, hours) in INSTALLERS.items():
            await connection.execute(User.__table__.insert().values(
                id=key, first_name=name, last_name="Installer", username=name.lower(), employee_id=uuid.uuid4(), email=f"{name}@example.test", password="x"))
            await connection.execute(InstallCompletion.__table__.insert().values(
                id=key, fab_id=key, installer_id=key, install_date=AT, completion_date=AT, total_sqft_installed="10", is_completed=True, status_id=1, created_at=AT))
            await connection.execute(InstallerJobTimerSession.__table__.insert().values(
                id=key, job_id=1, fab_id=key, installer_id=key, installer_role="lead", status="stopped", session_start_at=AT, total_work_seconds=3600 * hours,
                total_pause_seconds=1800, sqft_installed=10.0, sqft_not_installed=0.0, created_by=1, created_at=AT))
            await connection.execute(InstallerRateHistory.__table__.insert().values(
                id=key, installer_id=key, hourly_rate=rate, effective_from=datetime(2026, 1, 1), is_active=True, created_by=1, created_at=AT))
    async with async_sessionmaker(engine, class_=AsyncSession)() as session:
        yield session
    await engine.dispose()


async def _report(db, **filters):
    arguments = {"start_date": DAY, "end_date": DAY, "installer_id": None, "installer_name": None, "top_n": 25, **filters}
    response = await get_owner_install_performance_report(db=db, current_user=None, **arguments)
    data = json.loads(response.body)["data"]
    return data, {row["installer_id"]: (row["work_hours"], row["labor_cost"]) for row in data["installer_breakdown"]}


async def test_everybody_has_hours_and_labor_cost_without_a_filter(db):
    data, rows = await _report(db)
    assert rows == {1: (2.0, 40.0), 2: (5.0, 150.0), 3: (1.0, 40.0)}
    assert (data["summary"]["total_work_hours"], data["summary"]["total_labor_cost"]) == (8.0, 230.0)
    assert data["filters"]["installer_id"] is None


async def test_one_installer_can_still_be_chosen(db):
    data, rows = await _report(db, installer_id=2)
    assert rows == {2: (5.0, 150.0)} and data["filters"]["installer_id"] == 2
