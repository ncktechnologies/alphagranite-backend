"""User preferences (M1 T5): each user keeps their own table defaults across devices."""
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.app.database import get_db
from src.app.database.user_preference import UserPreference
from src.app.middleware.jwt_auth import get_current_user
from src.app.routers import preferences as preferences_router


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(UserPreference.__table__.create)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


def make_client(session_factory, user_id=None) -> TestClient:
    app = FastAPI()
    app.include_router(preferences_router.router, prefix="/api/v1")

    async def db_override():
        async with session_factory() as db:
            yield db

    app.dependency_overrides[get_db] = db_override
    if user_id is not None:
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=user_id)
    return TestClient(app)


@pytest.mark.asyncio
async def test_a_new_user_has_no_preferences(session_factory):
    response = make_client(session_factory, 1).get("/api/v1/me/preferences")
    assert response.status_code == 200
    assert response.json()["data"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    [
        "Jane Smith",
        50,
        True,
        {"id": 21, "name": "Jane Smith"},
        ["fab_id", "job_no"],
    ],
)
async def test_a_saved_preference_comes_back_as_saved(session_factory, value):
    client = make_client(session_factory, 1)
    saved = client.put("/api/v1/me/preferences/sct.sales_person", json={"value": value})
    assert saved.status_code == 200
    assert saved.json()["data"]["key"] == "sct.sales_person"
    assert saved.json()["data"]["value"] == value
    assert saved.json()["data"]["updated_at"]
    assert client.get("/api/v1/me/preferences").json()["data"] == {"sct.sales_person": value}


@pytest.mark.asyncio
async def test_saving_again_replaces_the_value_without_a_second_row(session_factory):
    client = make_client(session_factory, 1)
    client.put("/api/v1/me/preferences/table.view-all-fabs.page_size", json={"value": 25})
    client.put("/api/v1/me/preferences/table.view-all-fabs.page_size", json={"value": 100})

    assert client.get("/api/v1/me/preferences").json()["data"] == {"table.view-all-fabs.page_size": 100}
    async with session_factory() as db:
        assert (await db.execute(select(func.count()).select_from(UserPreference))).scalar_one() == 1


@pytest.mark.asyncio
async def test_preferences_are_private_to_each_user(session_factory):
    jane = make_client(session_factory, 1)
    sam = make_client(session_factory, 2)
    jane.put("/api/v1/me/preferences/sct.sales_person", json={"value": "Jane Smith"})
    sam.put("/api/v1/me/preferences/sct.sales_person", json={"value": "Sam Lee"})
    sam.put("/api/v1/me/preferences/table.jobs.page_size", json={"value": 50})

    assert jane.get("/api/v1/me/preferences").json()["data"] == {"sct.sales_person": "Jane Smith"}
    assert sam.get("/api/v1/me/preferences").json()["data"] == {
        "sct.sales_person": "Sam Lee",
        "table.jobs.page_size": 50,
    }
    # Removing Sam's does not touch Jane's.
    assert sam.delete("/api/v1/me/preferences/sct.sales_person").status_code == 200
    assert jane.get("/api/v1/me/preferences").json()["data"] == {"sct.sales_person": "Jane Smith"}
    assert sam.get("/api/v1/me/preferences").json()["data"] == {"table.jobs.page_size": 50}


@pytest.mark.asyncio
async def test_removing_a_preference_that_is_not_set_is_fine(session_factory):
    response = make_client(session_factory, 1).delete("/api/v1/me/preferences/sct.sales_person")
    assert response.status_code == 200
    assert response.json()["data"] == {"key": "sct.sales_person", "removed": False}


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["Bad Key", "UPPER", "a" * 101, "semi;colon", ".starts-with-dot"])
async def test_an_invalid_key_is_rejected(session_factory, key):
    response = make_client(session_factory, 1).put(f"/api/v1/me/preferences/{key}", json={"value": 1})
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_the_value_is_required_and_limited_in_size(session_factory):
    client = make_client(session_factory, 1)
    assert client.put("/api/v1/me/preferences/sct.sales_person", json={}).status_code == 422
    too_big = client.put("/api/v1/me/preferences/sct.sales_person", json={"value": "x" * 5000})
    assert too_big.status_code == 422
    assert "too large" in str(too_big.json()).lower()
    assert client.get("/api/v1/me/preferences").json()["data"] == {}


@pytest.mark.asyncio
async def test_a_user_cannot_keep_an_unlimited_number_of_preferences(session_factory):
    client = make_client(session_factory, 1)
    async with session_factory() as db:
        db.add_all(
            UserPreference(user_id=1, key=f"k{i}", value=i)
            for i in range(preferences_router.MAX_PREFERENCES_PER_USER)
        )
        await db.commit()

    assert client.put("/api/v1/me/preferences/one-more", json={"value": 1}).status_code == 400
    # An existing key can still be changed at the limit.
    assert client.put("/api/v1/me/preferences/k0", json={"value": "changed"}).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, path",
    [
        ("get", "/api/v1/me/preferences"),
        ("put", "/api/v1/me/preferences/sct.sales_person"),
        ("delete", "/api/v1/me/preferences/sct.sales_person"),
    ],
)
async def test_preferences_need_a_signed_in_user(session_factory, method, path):
    client = make_client(session_factory)  # no signed-in user
    kwargs = {"json": {"value": 1}} if method == "put" else {}
    assert getattr(client, method)(path, **kwargs).status_code == 401
