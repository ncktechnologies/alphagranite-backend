"""P3-01: the file routes serve a strip-merged copy of a PDF and never touch the stored original."""
import asyncio
import io
import os
import threading
import time

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, UploadFile
from pypdf import PdfReader
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import src.app.database.model_registry  # noqa: F401
from src.app.database.file import File
from src.app.routers import file as file_router
from src.app.routers import jobs as jobs_router
from src.app.routers import public_files
from src.app.service import pdf_clean_copy
from src.app.service.file import FileService
from src.app.utils import config as app_config
from tests.test_pdf_strip_merge import COLOURS, _separate_images_pdf, strip_pdf

pytestmark = pytest.mark.asyncio

VIEW_ROUTES = ["/api/v1/files/{id}/view", "/files/{id}/view", "/api/v1/jobs/7/media/{id}/view"]


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest_asyncio.fixture
async def engine():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: File.__table__.create(sync))
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def client(engine):
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def get_db():
        async with sessions() as session:
            yield session

    app = FastAPI()
    app.include_router(file_router.router)
    app.include_router(public_files.router, prefix="/api/v1")
    app.include_router(jobs_router.router, prefix="/api/v1")
    app.dependency_overrides[app_config.get_db] = get_db
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


@pytest_asyncio.fixture
async def stored(engine, tmp_path):
    """Store a file the way an upload does; returns (file id, path on disk)."""
    counter = iter(range(1, 100))

    async def store(data: bytes, name: str = "layout.pdf", file_type: str = "application/pdf"):
        file_id = next(counter)
        path = tmp_path / f"stored-{file_id}{os.path.splitext(name)[1]}"
        path.write_bytes(data)
        async with engine.begin() as conn:
            await conn.execute(File.__table__.insert(), {
                "id": file_id, "name": name, "file_path": str(path), "file_type": file_type,
                "file_size": str(len(data)), "job_id": 7,
            })
        return file_id, path

    return store


def _images_drawn(pdf: bytes) -> int:
    return len(list(PdfReader(io.BytesIO(pdf)).pages[0].images))


def _derived_files(path):
    return sorted(p.name for p in path.parent.iterdir() if p.name.startswith(path.name) and p != path)


@pytest.mark.parametrize("route", VIEW_ROUTES)
async def test_a_strip_pdf_is_served_merged_and_the_stored_file_is_untouched(client, stored, route):
    original = strip_pdf()
    file_id, path = await stored(original)

    response = await client.get(route.format(id=file_id))

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"].startswith("inline")
    assert "layout.pdf" in response.headers["content-disposition"]
    assert response.content != original
    assert _images_drawn(original) == len(COLOURS) and _images_drawn(response.content) == 1
    assert "cache-control" not in response.headers
    assert path.read_bytes() == original
    assert _derived_files(path) == [path.name + pdf_clean_copy.MERGED_SUFFIX]


@pytest.mark.parametrize("route", VIEW_ROUTES)
async def test_original_true_returns_the_stored_bytes(client, stored, route):
    original = strip_pdf()
    file_id, path = await stored(original)

    response = await client.get(route.format(id=file_id), params={"original": "true"})

    assert response.status_code == 200
    assert response.content == original
    assert _derived_files(path) == []          # asking for the original does no work


async def test_the_merged_copy_is_made_once_and_reused(client, stored, monkeypatch):
    file_id, path = await stored(strip_pdf())
    first = await client.get(f"/api/v1/files/{file_id}/view")

    def must_not_run(data):
        raise AssertionError("merged again instead of using the cached copy")

    monkeypatch.setattr(pdf_clean_copy, "merge_strip_images_or_raise", must_not_run)
    second = await client.get(f"/api/v1/files/{file_id}/view")

    assert second.status_code == 200
    assert second.content == first.content
    assert _images_drawn(second.content) == 1


@pytest.mark.parametrize("route", VIEW_ROUTES)
async def test_when_merging_fails_the_original_is_served(client, stored, monkeypatch, route):
    original = strip_pdf()
    file_id, path = await stored(original)

    def explode(data):
        raise RuntimeError("merge blew up")

    monkeypatch.setattr(pdf_clean_copy, "merge_strip_images_or_raise", explode)
    response = await client.get(route.format(id=file_id))

    assert response.status_code == 200
    assert response.content == original
    assert path.read_bytes() == original
    assert not os.path.exists(pdf_clean_copy.merged_copy_path(str(path)))


async def test_when_the_copy_cannot_be_written_the_original_is_served(client, stored, monkeypatch):
    original = strip_pdf()
    file_id, path = await stored(original)

    def no_space(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(pdf_clean_copy.tempfile, "mkstemp", no_space)
    response = await client.get(f"/api/v1/files/{file_id}/view")

    assert response.status_code == 200
    assert response.content == original
    assert _derived_files(path) == []


async def test_a_slow_merge_does_not_hold_the_request_and_is_ready_for_the_next_view(stored, monkeypatch):
    original = strip_pdf()
    _, path = await stored(original)
    release = threading.Event()
    real_merge = pdf_clean_copy.merge_strip_images_or_raise
    calls = []

    def slow(data):
        calls.append(1)
        release.wait(10)
        return real_merge(data)

    monkeypatch.setattr(pdf_clean_copy, "merge_strip_images_or_raise", slow)
    started = time.monotonic()
    served = await pdf_clean_copy.clean_pdf_path(str(path), wait_seconds=0.05)
    assert served == str(path)                      # the original, without waiting for the merge
    assert time.monotonic() - started < 5
    assert await pdf_clean_copy.clean_pdf_path(str(path), wait_seconds=0.05) == str(path)
    assert calls == [1]                             # the second view joined the merge already running

    release.set()
    served = await pdf_clean_copy.clean_pdf_path(str(path), wait_seconds=10)
    assert served == pdf_clean_copy.merged_copy_path(str(path))
    assert calls == [1]


async def test_a_stand_in_original_is_not_left_in_the_browser_cache(client, stored, monkeypatch):
    original = strip_pdf()
    file_id, path = await stored(original)
    release = threading.Event()
    real_merge = pdf_clean_copy.merge_strip_images_or_raise

    def slow(data):
        release.wait(10)
        return real_merge(data)

    monkeypatch.setattr(pdf_clean_copy, "merge_strip_images_or_raise", slow)
    monkeypatch.setattr(pdf_clean_copy, "WAIT_SECONDS", 0.05)
    waiting = await client.get(f"/api/v1/files/{file_id}/view")
    assert waiting.content == original
    assert waiting.headers["cache-control"] == "no-store"    # or the browser would keep the stripes

    release.set()
    monkeypatch.setattr(pdf_clean_copy, "WAIT_SECONDS", 10)
    ready = await client.get(f"/api/v1/files/{file_id}/view")
    assert _images_drawn(ready.content) == 1
    assert "cache-control" not in ready.headers


async def test_a_pdf_without_strips_is_served_as_stored_and_examined_only_once(client, stored, monkeypatch):
    original = _separate_images_pdf()
    file_id, path = await stored(original)

    first = await client.get(f"/api/v1/files/{file_id}/view")
    assert first.content == original
    assert "cache-control" not in first.headers
    assert _derived_files(path) == [path.name + pdf_clean_copy.NOTHING_SUFFIX]

    def must_not_run(data):
        raise AssertionError("examined again")

    monkeypatch.setattr(pdf_clean_copy, "merge_strip_images_or_raise", must_not_run)
    second = await client.get(f"/api/v1/files/{file_id}/view")
    assert second.content == original


async def test_only_pdfs_are_examined(client, stored, monkeypatch):
    def must_not_run(data):
        raise AssertionError("a non-PDF was examined")

    monkeypatch.setattr(pdf_clean_copy, "merge_strip_images_or_raise", must_not_run)
    jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 64
    file_id, path = await stored(jpeg, name="slab.jpg", file_type="image/jpeg")

    response = await client.get(f"/api/v1/files/{file_id}/view")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.content == jpeg
    assert _derived_files(path) == []


async def test_a_file_named_pdf_that_is_not_one_is_served_as_stored(client, stored):
    garbage = b"this is not a pdf" * 50
    file_id, path = await stored(garbage)

    response = await client.get(f"/api/v1/files/{file_id}/view")

    assert response.status_code == 200
    assert response.content == garbage
    assert path.read_bytes() == garbage


async def test_a_replaced_original_is_merged_again(stored):
    _, path = await stored(strip_pdf())
    merged_path = await pdf_clean_copy.clean_pdf_path(str(path))
    assert merged_path == pdf_clean_copy.merged_copy_path(str(path))

    newer = _separate_images_pdf()
    path.write_bytes(newer)
    os.utime(path, (time.time() + 5, time.time() + 5))   # stored after the copy was made

    assert await pdf_clean_copy.clean_pdf_path(str(path)) == str(path)


async def test_missing_files_still_answer_404(client, stored):
    file_id, path = await stored(strip_pdf())
    path.unlink()

    assert (await client.get(f"/api/v1/files/{file_id}/view")).status_code == 404
    assert (await client.get("/api/v1/files/999/view")).status_code == 404


async def _wait_for(path, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if os.path.exists(path):
            return True
        await asyncio.sleep(0.02)
    return False


async def test_an_uploaded_pdf_gets_its_merged_copy_in_the_background(engine, tmp_path):
    original = strip_pdf()
    upload = UploadFile(filename="layout.pdf", file=io.BytesIO(original))
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as db:
        saved = await FileService.upload_file(db=db, file=upload, user_id=1, directory=str(tmp_path), file_type="application/pdf")

    stored_path = saved["file_path"]
    assert await _wait_for(pdf_clean_copy.merged_copy_path(stored_path))
    with open(stored_path, "rb") as handle:
        assert handle.read() == original


async def test_deleting_a_file_removes_its_merged_copy(engine, stored):
    file_id, path = await stored(strip_pdf())
    merged_path = await pdf_clean_copy.clean_pdf_path(str(path))
    assert os.path.exists(merged_path)

    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as db:
        assert await FileService.delete_file(db, file_id) is True

    assert not path.exists()
    assert _derived_files(path) == []
