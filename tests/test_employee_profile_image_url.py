import pytest

from src.app.utils import enrichment


def _stub_get_file(monkeypatch, file_data):
    async def fake_get_file(db, file_id):
        return file_data

    monkeypatch.setattr(enrichment.FileService, "get_file", fake_get_file)


@pytest.mark.asyncio
async def test_employee_without_photo_has_null_image_url():
    result = await enrichment.enrich_employee_with_profile_image(
        object(), {"id": 1, "profile_image_id": None}
    )

    assert result["profile_image_url"] is None


@pytest.mark.asyncio
async def test_employee_with_missing_file_record_has_null_image_url(monkeypatch):
    _stub_get_file(monkeypatch, None)

    result = await enrichment.enrich_employee_with_profile_image(
        object(), {"id": 1, "profile_image_id": 9}
    )

    assert result["profile_image_url"] is None


@pytest.mark.asyncio
async def test_employee_with_photo_keeps_file_view_url(monkeypatch):
    url = "https://api.example.com/api/v1/files/9/view"
    _stub_get_file(monkeypatch, {"id": 9, "url": url})

    result = await enrichment.enrich_employee_with_profile_image(
        object(), {"id": 1, "profile_image_id": 9}
    )

    assert result["profile_image_url"] == url
