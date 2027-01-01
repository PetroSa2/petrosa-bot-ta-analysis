"""A refused config save is not a validation error: petrosa-cio waits 300 s on that code (#420)."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ta_bot.api.config_routes import (
    router,
    set_app_config_manager,
    set_config_manager,
)
from ta_bot.services.app_config_manager import AppConfigManager
from ta_bot.services.config_manager import StrategyConfigManager
from ta_bot.services.data_manager_config_client import DataManagerConfigClient
from ta_bot.services.strategy_config_store import DataManagerStrategyConfigStore

APP_CONFIG = {
    "enabled_strategies": ["range_break_pop", "minervini_trend_template"],
    "symbols": ["BTCUSDT"],
    "candle_periods": ["15m"],
    "min_confidence": 0.7,
    "max_confidence": 0.95,
    "max_positions": 10,
    "position_sizes": [100],
}
STORED = {**APP_CONFIG, "parameters": {"rsi_period": 2}, "version": 7}
STRATEGY = "/strategies/rsi_extreme_reversal/config"
# route, values that pass validation, values that do not
ROUTES = [
    (
        "/config/application",
        {"enabled_strategies": ["range_break_pop"]},
        {"enabled_strategies": ["no_such_strategy"]},
    ),
    (
        STRATEGY,
        {"parameters": {"rsi_period": 3}},
        {"parameters": {"rsi_period": "x"}},
    ),
    (
        f"{STRATEGY}/BTCUSDT",
        {"parameters": {"rsi_period": 3}},
        {"parameters": {"rsi_period": "x"}},
    ),
]
ROUTE_IDS = ["application", "global", "symbol"]


def http_answer(status):
    response = MagicMock(status=status)
    response.json = AsyncMock(return_value={"success": True, "data": STORED})
    return MagicMock(
        __aenter__=AsyncMock(return_value=response),
        __aexit__=AsyncMock(return_value=False),
    )


@pytest.fixture
def session():
    """Data Manager at the HTTP level: every read is good, each test sets the save."""
    return MagicMock(
        get=MagicMock(return_value=http_answer(200)),
        post=MagicMock(return_value=http_answer(200)),
    )


@pytest.fixture
def api(session):
    """The real routes, managers and client."""
    client = DataManagerConfigClient(base_url="http://data-manager")
    client._session = session
    store = DataManagerStrategyConfigStore(client)
    store._connected = True
    app_manager = AppConfigManager(client)
    app_manager._last_allowlist_report = ()
    set_app_config_manager(app_manager)
    set_config_manager(StrategyConfigManager(store=store))
    app = FastAPI()
    app.include_router(router)
    yield TestClient(app)
    set_app_config_manager(None)
    set_config_manager(None)


@pytest.mark.parametrize(("route", "valid", "_invalid"), ROUTES, ids=ROUTE_IDS)
@pytest.mark.parametrize(
    "save",
    [http_answer(503), http_answer(500), TimeoutError()],
    ids=["status-503", "status-500", "timeout"],
)
def test_a_save_that_is_not_confirmed(api, session, save, route, valid, _invalid):
    session.post.side_effect = [save]

    body = api.post(route, json={**valid, "changed_by": "test"}).json()

    session.post.assert_called_once()
    assert body["success"] is False
    assert body["error"]["code"] == "CONFIG_UNAVAILABLE"
    assert "save was not confirmed" in body["error"]["message"]


@pytest.mark.parametrize(("route", "_valid", "invalid"), ROUTES, ids=ROUTE_IDS)
def test_values_that_fail_validation(api, session, route, _valid, invalid):
    body = api.post(route, json={**invalid, "changed_by": "test"}).json()

    assert body["success"] is False
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert body["error"]["details"]["errors"]
    session.post.assert_not_called()


@pytest.mark.parametrize(("route", "valid", "_invalid"), ROUTES, ids=ROUTE_IDS)
def test_an_accepted_save(api, session, route, valid, _invalid):
    body = api.post(route, json={**valid, "changed_by": "test"}).json()

    assert body["success"] is True, body
    session.post.assert_called_once()


def test_an_application_rollback_that_is_not_saved_stays_a_failed_rollback(
    api, session
):
    audit = http_answer(200)
    audit.__aenter__.return_value.json.return_value = [
        {
            "action": "UPDATE",
            "old_parameters": APP_CONFIG,
            "new_parameters": APP_CONFIG,
            "changed_by": "test",
            "changed_at": "2026-12-31T00:00:00Z",
        }
    ]
    session.get.side_effect = lambda url, **_: (
        audit if "/audit/" in url else http_answer(200)
    )
    session.post.side_effect = [http_answer(503)]

    body = api.post("/config/application/rollback", json={"changed_by": "test"}).json()

    session.post.assert_called_once()
    assert body["success"] is False
    assert body["error"]["code"] == "ROLLBACK_FAILED"
