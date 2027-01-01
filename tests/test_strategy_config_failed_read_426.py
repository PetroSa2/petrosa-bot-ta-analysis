"""A failed read of a strategy config never leads to a save over the stored one (#426)."""

import copy
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ta_bot.api.config_routes import router, set_config_manager
from ta_bot.services.config_manager import StrategyConfigManager
from ta_bot.services.data_manager_config_client import DataManagerConfigClient
from ta_bot.services.strategy_config_store import DataManagerStrategyConfigStore
from ta_bot.strategies.defaults import get_strategy_defaults

STRATEGY = "rsi_extreme_reversal"
RISK = {
    "stop_loss_pct": 0.02,
    "take_profit_pct": 0.05,
    "leverage": 3,
    "max_hold_hours": 6,
}
STORED = {"parameters": RISK, "version": 9}
CONFIG = f"/strategies/{STRATEGY}/config"
ROUTES = pytest.mark.parametrize(
    "route", [CONFIG, f"{CONFIG}/BTCUSDT"], ids=["global", "symbol"]
)
FAILURES = pytest.mark.parametrize(
    "failure",
    [500, 503, TimeoutError(), aiohttp.ClientConnectionError("refused")],
    ids=["status-500", "status-503", "timeout", "connection"],
)
CHANGE = {"parameters": {"rsi_period": 3}, "changed_by": "test"}


class DataManager:
    """Data Manager at the HTTP level: one stored config per URL, and answers set to fail."""

    def __init__(self):
        self.stored = {"global": copy.deepcopy(STORED)}
        self.failures = []
        self.writes = []

    @staticmethod
    def _reply(status, body):
        response = MagicMock(status=status)
        response.json = AsyncMock(return_value=copy.deepcopy(body))
        return MagicMock(
            __aenter__=AsyncMock(return_value=response),
            __aexit__=AsyncMock(return_value=False),
        )

    @staticmethod
    def _key(url):
        return url.partition("?symbol=")[2] or "global"

    def get(self, url, **_):
        if self.failures:
            failure = self.failures.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return self._reply(failure, {})
        config = self.stored.get(self._key(url))
        return self._reply(200 if config else 404, {"success": True, "data": config})

    def post(self, url, json, **_):
        self.writes.append(url)
        if "/rollback/" in url:
            parameters = {"rsi_period": 5}
        else:
            parameters = json["parameters"]
        self.stored[self._key(url)] = {"parameters": parameters, "version": 10}
        return self._reply(200, {"success": True})

    def delete(self, url, **_):
        self.stored.pop(self._key(url), None)
        return self._reply(200, {"success": True})


@pytest.fixture
def data_manager():
    return DataManager()


@pytest.fixture
def manager(data_manager):
    client = DataManagerConfigClient(base_url="http://data-manager")
    client._session = data_manager
    store = DataManagerStrategyConfigStore(client)
    store._connected = True
    return StrategyConfigManager(store=store)


@pytest.fixture
def api(manager):
    """The real routes, manager, store and client."""
    set_config_manager(manager)
    app = FastAPI()
    app.include_router(router)
    yield TestClient(app)
    set_config_manager(None)


def assert_unavailable(body):
    assert body["success"] is False, body
    assert body["error"]["code"] == "CONFIG_UNAVAILABLE"


@ROUTES
@FAILURES
@pytest.mark.parametrize("failed_reads", [1, 2])
def test_stop_target_leverage_and_hold_time_survive_a_failed_read(
    api, manager, data_manager, route, failure, failed_reads
):
    data_manager.failures = [failure] * failed_reads

    bodies = []
    for _ in range(failed_reads):
        bodies.append(api.get(route).json())
        manager._cache.clear()

    assert data_manager.stored == {"global": STORED}
    assert data_manager.writes == []
    for body in bodies:
        assert_unavailable(body)
    assert api.get(route).json()["data"]["parameters"] == RISK


@ROUTES
def test_nothing_stored_serves_the_defaults_and_saves_nothing(api, data_manager, route):
    data_manager.stored.clear()

    data = api.get(route).json()["data"]

    assert (data["source"], data["version"]) == ("default", 0)
    assert data["parameters"] == get_strategy_defaults(STRATEGY)
    assert data_manager.writes == []


@pytest.mark.asyncio
@FAILURES
@pytest.mark.parametrize("symbol", [None, "BTCUSDT"])
async def test_the_last_good_settings_stay_in_force(
    manager, data_manager, symbol, failure
):
    await manager.get_config(STRATEGY, symbol)
    manager._cache.clear()
    data_manager.failures = [failure]

    result = await manager.get_config(STRATEGY, symbol)

    assert (result["source"], result["version"]) == ("last_good", 9)
    assert result["parameters"] == RISK


@pytest.mark.asyncio
async def test_a_failed_symbol_read_does_not_serve_the_global_config(
    manager, data_manager
):
    data_manager.stored["BTCUSDT"] = {"parameters": {"leverage": 1}, "version": 2}
    data_manager.failures = [503]

    result = await manager.get_config(STRATEGY, "BTCUSDT")

    assert (result["source"], result["parameters"]) == ("unavailable", {})


@ROUTES
@pytest.mark.parametrize("read_before", [True, False])
def test_a_save_after_a_failed_read_is_refused(
    api, manager, data_manager, route, read_before
):
    if read_before:
        api.get(route)
        manager._cache.clear()
    data_manager.failures = [503]

    assert_unavailable(api.post(route, json=CHANGE).json())
    assert_unavailable(api.get(route).json())

    assert data_manager.writes == []
    assert data_manager.stored == {"global": STORED}


@pytest.mark.asyncio
async def test_an_accepted_save_is_the_last_good_config(manager, data_manager):
    saved, _, _ = await manager.set_config(STRATEGY, {"rsi_period": 3}, "test")
    data_manager.failures = [503]

    result = await manager.get_config(STRATEGY)

    assert saved is True
    assert (result["source"], result["version"]) == ("last_good", 10)
    assert result["parameters"] == {"rsi_period": 3}


def test_a_failed_read_after_a_rollback(api, data_manager):
    api.get(CONFIG)
    data_manager.failures = [503]

    body = api.post(f"/strategies/{STRATEGY}/rollback", json={"changed_by": "t"}).json()

    assert body["success"] is False
    assert "Rolled back" in str(body["error"]["details"]["errors"])
    assert len(data_manager.writes) == 1
    assert data_manager.stored["global"]["parameters"] == {"rsi_period": 5}


@pytest.mark.asyncio
async def test_a_failed_read_after_a_delete(manager, data_manager):
    await manager.get_config(STRATEGY)
    assert await manager.delete_config(STRATEGY, "test") == (True, [])
    data_manager.failures = [503]

    result = await manager.get_config(STRATEGY)

    assert (result["source"], result["parameters"]) == ("unavailable", {})
    assert data_manager.writes == []


@pytest.mark.asyncio
async def test_the_strategy_list_survives_a_failed_read(manager, data_manager):
    manager.store.list_symbol_overrides = AsyncMock(return_value=[])
    data_manager.failures = [503]

    rows = await manager.list_strategies()

    assert [row["has_global_config"] for row in rows[:2]] == [False, True]
    assert data_manager.writes == []
