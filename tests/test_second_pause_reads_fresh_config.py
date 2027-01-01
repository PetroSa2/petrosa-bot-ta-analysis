"""A second strategy pause must not switch the first one back on (#424)."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ta_bot.api.config_routes import router, set_app_config_manager
from tests.test_failed_config_read import GOOD, Bot

A, B, C = "range_break_pop", "minervini_trend_template", "rsi_extreme_reversal"
ROUTE = "/config/application"


def context(status, data=None):
    response = MagicMock(status=status)
    response.json = AsyncMock(return_value={"success": True, "data": data})
    return MagicMock(
        __aenter__=AsyncMock(return_value=response),
        __aexit__=AsyncMock(return_value=False),
    )


class Store:
    """Data Manager at the HTTP level: one stored config shared by every pod."""

    def __init__(self):
        self.doc = {**GOOD, "enabled_strategies": [A, B, C]}
        self.reads = self.saves = 0
        self.fail_reads = self.time_out_next_save = self.refuse_next_save = False

    def get(self, _url, **_):
        self.reads += 1
        return context(503 if self.fail_reads else 200, dict(self.doc))

    def post(self, _url, json, **_):
        self.saves += 1
        if self.refuse_next_save:
            self.refuse_next_save = False
            return context(503)
        self.doc = {**self.doc, **json, "version": self.doc["version"] + 1}
        if self.time_out_next_save:
            self.time_out_next_save = False
            raise TimeoutError
        return context(200)


def pod(store) -> Bot:
    bot = Bot()
    bot.client._session = MagicMock(get=store.get, post=store.post)
    return bot


def api(bot) -> TestClient:
    """Point the real routes at this pod."""
    set_app_config_manager(bot.manager)
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


@pytest.fixture(autouse=True)
def _reset_manager():
    yield
    set_app_config_manager(None)


def read(bot) -> list[str]:
    body = api(bot).get(ROUTE).json()
    assert body["success"] is True, body
    return body["data"]["enabled_strategies"]


def save(bot, **values) -> dict:
    return api(bot).post(ROUTE, json={**values, "changed_by": "test"}).json()


def pause(bot, name) -> dict:
    return save(bot, enabled_strategies=[s for s in read(bot) if s != name])


async def warm_pods(store):
    pods = pod(store), pod(store)
    for bot in pods:
        await bot.manager.get_config()
    return pods


@pytest.mark.asyncio
async def test_pauses_on_two_pods_both_hold():
    store = Store()
    one, two = await warm_pods(store)

    assert pause(one, A)["success"]
    assert pause(two, B)["success"]

    assert store.doc["enabled_strategies"] == [C]


@pytest.mark.asyncio
async def test_a_refused_pause_tried_again_keeps_the_pause_of_the_other_pod():
    store = Store()
    one, two = await warm_pods(store)
    store.refuse_next_save = True
    assert pause(one, A)["error"]["code"] == "CONFIG_UNAVAILABLE"

    assert pause(two, B)["success"]
    assert pause(one, A)["success"]

    assert store.doc["enabled_strategies"] == [C]


@pytest.mark.asyncio
async def test_a_route_read_updates_the_list_that_pod_runs():
    store = Store()
    one, two = await warm_pods(store)
    assert pause(one, A)["success"]

    assert read(two) == [B, C]
    assert await two.cycle() == sorted([B, C])


@pytest.mark.asyncio
async def test_left_out_fields_come_from_the_store():
    store = Store()
    one, two = await warm_pods(store)

    assert pause(one, A)["success"]
    assert save(two, max_positions=3)["success"]

    assert store.doc["enabled_strategies"] == [B, C]


async def unconfirmed_pause():
    store = Store()
    bot = pod(store)
    await bot.manager.get_config()
    store.time_out_next_save = True
    body = save(bot, enabled_strategies=[B, C])
    assert body["error"]["code"] == "CONFIG_UNAVAILABLE"
    return store, bot


@pytest.mark.asyncio
async def test_unconfirmed_save_then_routes():
    store, bot = await unconfirmed_pause()

    assert read(bot) == [B, C]
    assert pause(bot, B)["success"]
    assert store.doc["enabled_strategies"] == [C]


@pytest.mark.asyncio
async def test_unconfirmed_save_then_cycle():
    _, bot = await unconfirmed_pause()

    assert await bot.cycle() == sorted([B, C])


@pytest.mark.asyncio
async def test_failed_route_read_does_not_touch_the_cache():
    store, bot = await unconfirmed_pause()
    store.fail_reads = True
    assert api(bot).get(ROUTE).json()["error"]["code"] == "CONFIG_UNAVAILABLE"
    store.fail_reads = False

    assert await bot.cycle() == sorted([B, C])


@pytest.mark.asyncio
async def test_unconfirmed_save_keeps_the_last_good_list():
    store, bot = await unconfirmed_pause()
    store.fail_reads = True

    assert await bot.cycle() == sorted([A, B, C])


@pytest.mark.asyncio
async def test_failed_route_read_before_any_good_read_does_not_stop_the_next_cycle():
    store = Store()
    bot = pod(store)
    store.fail_reads = True
    assert api(bot).get(ROUTE).json()["error"]["code"] == "CONFIG_UNAVAILABLE"
    store.fail_reads = False

    assert await bot.cycle() == sorted([A, B, C])


@pytest.mark.asyncio
async def test_two_cycles_inside_the_ttl_read_once():
    store = Store()
    bot = pod(store)

    await bot.cycle()
    await bot.cycle()

    assert store.reads == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True], ids=["warm", "expired"])
async def test_failed_read_answers_unavailable_and_saves_nothing(expired):
    store = Store()
    bot = pod(store)
    await bot.manager.get_config()
    if expired:
        bot.manager._cache = (bot.manager._cache[0], 0.0)
    store.fail_reads = True

    for body in (api(bot).get(ROUTE).json(), save(bot, enabled_strategies=[C])):
        assert body["error"]["code"] == "CONFIG_UNAVAILABLE"
    assert store.saves == 0


@pytest.mark.asyncio
async def test_only_the_cached_read_reports_the_allowlist():
    bot = pod(Store())

    read(bot)
    bot.manager._report_missing_actionable_strategies.assert_not_awaited()
    bot.manager._invalidate_cache()
    await bot.manager.get_config()
    bot.manager._report_missing_actionable_strategies.assert_awaited_once()
