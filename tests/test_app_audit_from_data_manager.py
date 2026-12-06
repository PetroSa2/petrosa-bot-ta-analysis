"""petrosa-cio#437: the application audit comes from Data Manager's app_config_audit trail."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ta_bot.api.config_routes import router, set_app_config_manager
from ta_bot.services.app_config_manager import AppConfigManager

DM_ROW = {  # the shape Data Manager's GET /api/v1/config/audit/application returns
    "_id": "6929c6d7a1b2c3d4e5f60718",
    "config_type": "application",
    "action": "UPDATE",
    "old_parameters": {"enabled_strategies": ["band_fade_reversal", "other"]},
    "new_parameters": {"enabled_strategies": ["other"]},
    "changed_by": "petrosa-cio:band_fade_reversal",
    "changed_at": "2026-11-29T10:26:39.801000+00:00",
    "reason": "CIO_PAUSE: x",
    "version": 42,
    "strategy_id": None,
    "symbol": None,
}


def _manager(rows):
    dm = MagicMock()
    dm.get_app_audit_trail = AsyncMock(return_value=rows)
    return AppConfigManager(data_manager_client=dm), dm


@pytest.mark.asyncio
async def test_audit_trail_maps_data_manager_records():
    manager, dm = _manager([DM_ROW, {"changed_at": "bad"}])

    records = await manager.get_audit_trail(limit=50)

    dm.get_app_audit_trail.assert_awaited_once_with(limit=50)
    (record,) = records  # the malformed row is skipped, not fatal
    assert record.id == DM_ROW["_id"]
    assert record.action == "UPDATE"
    assert record.old_config == DM_ROW["old_parameters"]
    assert record.new_config == DM_ROW["new_parameters"]
    assert record.changed_by == "petrosa-cio:band_fade_reversal"
    assert record.changed_at.isoformat() == "2026-11-29T10:26:39.801000+00:00"


@pytest.mark.asyncio
async def test_audit_trail_without_a_data_manager_client_is_empty():
    manager = AppConfigManager(data_manager_client=None)
    assert await manager.get_audit_trail() == []


def test_audit_api_serves_the_data_manager_trail():
    manager, _ = _manager([DM_ROW])
    set_app_config_manager(manager)
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")

    body = TestClient(app).get("/api/v1/config/application/audit?limit=20").json()

    assert body["success"] is True
    (item,) = body["data"]
    assert item["changed_by"] == "petrosa-cio:band_fade_reversal"
    assert item["new_config"] == {"enabled_strategies": ["other"]}
    assert item["changed_at"].startswith("2026-11-29T10:26:39.801")


class _Response:
    def __init__(self, status, body):
        self.status, self._body = status, body

    async def json(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.mark.asyncio
async def test_client_reads_the_data_manager_application_audit():
    from ta_bot.services.data_manager_config_client import DataManagerConfigClient

    client = DataManagerConfigClient(base_url="http://dm:8000")
    session = MagicMock()
    session.get = MagicMock(return_value=_Response(200, [DM_ROW]))
    client._session = session

    assert await client.get_app_audit_trail(limit=7) == [DM_ROW]
    assert session.get.call_args.args[0] == (
        "http://dm:8000/api/v1/config/audit/application?limit=7"
    )

    session.get = MagicMock(return_value=_Response(503, {"detail": "down"}))
    assert await client.get_app_audit_trail() == []
    session.get = MagicMock(side_effect=RuntimeError("boom"))
    assert await client.get_app_audit_trail() == []
