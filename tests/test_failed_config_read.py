"""A failed application-config read must never widen the set of strategies that run (#416)."""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ta_bot.api.config_routes import router, set_app_config_manager
from ta_bot.core.signal_engine import SignalEngine
from ta_bot.services.app_config_manager import AppConfigManager
from ta_bot.services.data_manager_config_client import DataManagerConfigClient
from ta_bot.services.nats_listener import NATSListener

ALLOWED = ["range_break_pop", "minervini_trend_template"]
GOOD = {
    "enabled_strategies": ALLOWED,
    "symbols": ["BTCUSDT"],
    "candle_periods": ["15m"],
    "min_confidence": 0.7,
    "max_confidence": 0.95,
    "max_positions": 10,
    "position_sizes": [100],
    "version": 7,
}
# Data-manager answers 200 with version 0 when nothing is stored and when its own database read failed.
NO_CONFIG = {**GOOD, "enabled_strategies": [], "symbols": [], "version": 0}
FAILURES = [RuntimeError("connection refused"), 503, NO_CONFIG]
FAILURE_IDS = ["exception", "status-503", "version-0"]


def candles() -> pd.DataFrame:
    close = 100 + np.sin(np.arange(60))
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2026-01-01", periods=60, freq="15min"),
            "open": close,
            "high": close + 1,
            "low": close - 1,
            "close": close,
            "volume": 1000.0,
        }
    )


class Bot:
    """The real client, config manager, listener and engine; only HTTP and the strategies are fakes."""

    def __init__(self):
        self.client = DataManagerConfigClient(base_url="http://data-manager")
        self.client._session = MagicMock()
        self.manager = AppConfigManager(self.client)
        self.manager._report_missing_actionable_strategies = AsyncMock()
        self.ran = []
        engine = SignalEngine()
        engine._run_strategy = lambda _strategy, name, *_args: self.ran.append(name)
        self.publisher = MagicMock(publish_signals=AsyncMock())
        self.listener = NATSListener(
            nats_url="nats://localhost",
            signal_engine=engine,
            publisher=self.publisher,
            supported_symbols=["BTCUSDT"],
            supported_timeframes=["15m"],
            app_config_manager=self.manager,
        )
        self.listener.data_manager_gateway.fetch_candles = AsyncMock(
            return_value=candles()
        )

    def answer(self, reply):
        """Set what data-manager answers, and let the cached config expire."""
        response = MagicMock(status=reply if isinstance(reply, int) else 200)
        response.json = AsyncMock(return_value={"success": True, "data": reply})
        context = MagicMock(
            __aenter__=AsyncMock(return_value=response),
            __aexit__=AsyncMock(return_value=False),
        )
        failed = isinstance(reply, Exception)
        self.client._session.get = MagicMock(
            side_effect=reply if failed else None, return_value=context
        )
        if self.manager._cache:
            self.manager._cache = (self.manager._cache[0], 0.0)

    async def cycle(self) -> list[str]:
        self.ran.clear()
        await self.listener._process_symbol_extraction("BTCUSDT", "15m")
        return sorted(self.ran)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES, ids=FAILURE_IDS)
async def test_failed_read_keeps_the_last_good_strategies(failure, caplog):
    bot = Bot()
    bot.answer(GOOD)
    assert await bot.cycle() == sorted(ALLOWED)

    bot.answer(failure)
    with caplog.at_level(logging.WARNING, "ta_bot.services.app_config_manager"):
        assert await bot.cycle() == sorted(ALLOWED)
    assert "keeping version 7" in caplog.text

    bot.answer({**GOOD, "enabled_strategies": ["range_break_pop"], "version": 8})
    assert await bot.cycle() == ["range_break_pop"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES, ids=FAILURE_IDS)
async def test_no_good_read_since_start_runs_nothing_then_recovers(failure, caplog):
    bot = Bot()
    bot.answer(failure)
    with caplog.at_level(logging.WARNING, "ta_bot.services.app_config_manager"):
        assert await bot.cycle() == []
    assert "no strategy runs" in caplog.text
    bot.publisher.publish_signals.assert_not_awaited()

    bot.answer(GOOD)
    assert await bot.cycle() == sorted(ALLOWED)


@pytest.mark.asyncio
async def test_config_manager_error_runs_nothing():
    bot = Bot()
    bot.manager.get_config = AsyncMock(side_effect=RuntimeError("broken"))
    assert await bot.cycle() == []


@pytest.mark.asyncio
async def test_failed_read_after_an_accepted_write_keeps_the_written_list():
    bot = Bot()
    bot.answer(GOOD)
    await bot.cycle()
    bot.client.set_app_config = AsyncMock(return_value=True)
    written = {k: v for k, v in GOOD.items() if k != "version"}
    written["enabled_strategies"] = ["range_break_pop"]
    success, _, errors = await bot.manager.set_config(written, "test")
    assert success, errors

    bot.answer(503)
    assert await bot.cycle() == ["range_break_pop"]


@pytest.mark.asyncio
@pytest.mark.parametrize("target_version", [None, 6])
async def test_failed_read_after_a_rollback_does_not_run_the_old_list(target_version):
    bot = Bot()
    bot.answer(GOOD)
    await bot.cycle()
    bot.client.get_app_audit_trail = AsyncMock(return_value=[])
    bot.client.rollback_app_config = AsyncMock(return_value=True)
    bot.answer(503)
    await bot.manager.rollback_config("test", target_version=target_version)
    bot.client.rollback_app_config.assert_awaited_once()

    assert await bot.cycle() == []


def test_empty_list_runs_no_strategy_and_none_runs_all():
    engine = SignalEngine()
    ran: list[str] = []
    engine._run_strategy = lambda _strategy, name, *_args: ran.append(name)

    assert engine.analyze_candles(candles(), "BTCUSDT", "15m", []) == []
    assert ran == []

    engine.analyze_candles(candles(), "BTCUSDT", "15m", None)
    assert sorted(ran) == sorted(engine.strategies)


@pytest.mark.asyncio
async def test_strategy_settings_are_resolved_for_no_strategy_on_an_empty_list():
    bot = Bot()
    bot.listener.strategy_config_manager = MagicMock(get_config=AsyncMock())

    assert not await bot.listener._resolve_strategy_configs("BTCUSDT", [])
    bot.listener.strategy_config_manager.get_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_api_does_not_serve_or_save_a_list_it_could_not_read():
    bot = Bot()
    bot.answer(GOOD)
    await bot.manager.get_config()
    bot.answer(503)
    bot.client.set_app_config = AsyncMock(return_value=True)
    set_app_config_manager(bot.manager)
    app = FastAPI()
    app.include_router(router)
    api = TestClient(app)

    read = api.get("/config/application").json()
    update = api.post(
        "/config/application",
        json={"enabled_strategies": ALLOWED, "changed_by": "test", "reason": "test"},
    ).json()

    for body in (read, update):
        assert body["success"] is False
        assert body["error"]["code"] == "CONFIG_UNAVAILABLE"
    bot.client.set_app_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_startup_with_a_failed_read_saves_no_config():
    import ta_bot.main as main

    client = DataManagerConfigClient(base_url="http://data-manager")
    client.connect = AsyncMock()
    client.disconnect = AsyncMock()
    client.get_app_config = AsyncMock(return_value=client._get_default_config())
    client.set_app_config = AsyncMock(return_value=True)

    with (
        patch(
            "ta_bot.services.data_manager_config_client.DataManagerConfigClient",
            return_value=client,
        ),
        patch.object(main.AppConfigManager, "start", AsyncMock()),
        patch.object(main, "_signal"),
        patch.object(main, "setup_signal_handlers", None),
        patch.object(main, "attach_logging_handler", None),
        patch.object(main, "DataManagerConfigRateLimiter", None),
        patch.object(
            main,
            "start_health_server",
            AsyncMock(side_effect=RuntimeError("startup reached the health server")),
        ),
        pytest.raises(RuntimeError, match="startup reached the health server"),
    ):
        await main.main()

    client.get_app_config.assert_awaited()
    client.set_app_config.assert_not_awaited()


def test_api_does_not_serve_the_empty_default_as_the_stored_list():
    bot = Bot()
    bot.answer(503)
    set_app_config_manager(bot.manager)
    app = FastAPI()
    app.include_router(router)

    body = TestClient(app).get("/config/application").json()

    assert body["success"] is False
    assert body["error"]["code"] == "CONFIG_UNAVAILABLE"


def test_a_new_install_gets_its_first_list_from_a_post():
    bot = Bot()
    bot.answer(NO_CONFIG)
    bot.client.set_app_config = AsyncMock(return_value=True)
    set_app_config_manager(bot.manager)
    app = FastAPI()
    app.include_router(router)

    body = (
        TestClient(app)
        .post(
            "/config/application",
            json={
                "enabled_strategies": ALLOWED,
                "symbols": ["BTCUSDT"],
                "candle_periods": ["15m"],
                "changed_by": "test",
            },
        )
        .json()
    )

    assert body["success"] is True, body
    saved = bot.client.set_app_config.await_args.args[0]
    assert saved["enabled_strategies"] == ALLOWED
