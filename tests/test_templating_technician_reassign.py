"""The Template activity form reassigns technicians through PUT /templating/{id}."""
from unittest.mock import AsyncMock, patch

import pytest

from src.app.interface.business_schemas import TemplatingScheduleUpdate
from src.app.routers import templating as templating_router
from tests.test_templating_reschedule_count import make_db, record


@pytest.mark.asyncio
async def test_update_reassigns_technician():
    rec = record()
    rec.technician_id = 7
    with patch.object(templating_router, "_sync_fab_total_sqft", AsyncMock()):
        await templating_router.update_templating(
            1, TemplatingScheduleUpdate(technician_id=12), make_db(rec), type("U", (), {"id": 4})()
        )
    assert rec.technician_id == 12
    assert rec.reschedule_count == 0  # changing the technician alone is not a reschedule
