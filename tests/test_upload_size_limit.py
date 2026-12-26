"""Upload size limit: 100 MB per file, end to end.

The API limit (MAX_UPLOAD_SIZE), the nginx request limit and the web app's
limit must agree, or a file the screen accepts is refused further down.
"""
import io
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, UploadFile

from src.app.routers import file as file_router
from src.app.utils import config
from src.app.utils.upload_limits import (
    DEFAULT_MAX_UPLOAD_SIZE,
    ensure_upload_within_limit,
    format_upload_limit,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MB = 1024 * 1024


def upload(data: bytes, filename: str = "slab.pdf") -> UploadFile:
    return UploadFile(file=io.BytesIO(data), filename=filename)


def test_default_limit_is_100_mb(monkeypatch):
    assert DEFAULT_MAX_UPLOAD_SIZE == 100 * MB
    monkeypatch.delenv("MAX_UPLOAD_SIZE", raising=False)
    assert config.read_max_upload_size() == 100 * MB


def test_limit_can_still_be_set_from_the_environment(monkeypatch):
    monkeypatch.setenv("MAX_UPLOAD_SIZE", str(20 * MB))
    assert config.read_max_upload_size() == 20 * MB


def test_limit_reads_as_plain_megabytes():
    assert format_upload_limit(100 * MB) == "100 MB"
    assert format_upload_limit(5 * MB) == "5 MB"
    assert format_upload_limit(int(2.5 * MB)) == "2.5 MB"


@pytest.mark.asyncio
async def test_file_at_the_limit_is_accepted_and_rewound():
    data = b"x" * 1000
    file = upload(data)

    assert await ensure_upload_within_limit(file, max_bytes=1000) == 1000
    assert await file.read() == data  # rewound, so the route can still save it


@pytest.mark.asyncio
async def test_file_over_the_limit_is_refused_with_the_limit_in_the_message():
    with pytest.raises(HTTPException) as error:
        await ensure_upload_within_limit(upload(b"x" * (2 * MB + 1)), max_bytes=2 * MB)

    assert error.value.status_code == 413
    assert error.value.detail == "File too large. The largest file you can upload is 2 MB."


def _upload_file_call(file, settings):
    return file_router.upload_file(
        request=None, file=file, file_type=None, file_design=None, stage_name=None,
        job_id=None, directory="uploads", db=None, current_user=SimpleNamespace(id=1), settings=settings,
    )


@pytest.fixture
def saved(monkeypatch):
    calls = []

    async def fake_call_service(*args, **kwargs):
        calls.append(kwargs)
        return {"file_path": "uploads/x.pdf"}

    monkeypatch.setattr(file_router, "call_service", fake_call_service)
    return calls


@pytest.mark.asyncio
async def test_upload_route_refuses_an_oversized_file_before_saving(saved):
    settings = SimpleNamespace(MAX_UPLOAD_SIZE=10, ALLOWED_EXTENSIONS=["pdf"])

    with pytest.raises(HTTPException) as error:
        await _upload_file_call(upload(b"x" * 11), settings)

    assert error.value.status_code == 413
    assert saved == []


@pytest.mark.asyncio
async def test_upload_route_saves_a_file_within_the_limit(saved):
    settings = SimpleNamespace(MAX_UPLOAD_SIZE=10, ALLOWED_EXTENSIONS=["pdf"])

    response = await _upload_file_call(upload(b"x" * 10), settings)

    assert response["data"] == {"file_path": "uploads/x.pdf"}
    assert len(saved) == 1


@pytest.mark.asyncio
async def test_upload_route_still_refuses_a_disallowed_extension(saved):
    settings = SimpleNamespace(MAX_UPLOAD_SIZE=10, ALLOWED_EXTENSIONS=["pdf"])

    with pytest.raises(HTTPException) as error:
        await _upload_file_call(upload(b"x", filename="run.exe"), settings)

    assert error.value.status_code == 400
    assert saved == []


def _body_limits_in_mb(path: Path) -> list:
    """Every client_max_body_size in an nginx config, in MB."""
    units = {"k": 1 / 1024, "m": 1, "g": 1024}
    return [
        int(number) * units[unit.lower()]
        for number, unit in re.findall(r"client_max_body_size\s+(\d+)([kKmMgG])\s*;", path.read_text())
    ]


@pytest.mark.parametrize("relative_path", [
    "nginx/nginx.conf",
    "nginx/production.host.conf.example",
])
def test_nginx_lets_a_100_mb_file_and_a_batch_through(relative_path):
    limits = _body_limits_in_mb(REPO_ROOT / relative_path)

    assert limits, f"{relative_path} sets no client_max_body_size (nginx would default to 1 MB)"
    # The web app sends several files in one request, up to 500 MB, plus multipart overhead.
    assert min(limits) > 500
