"""Every strategy and indicator survives degenerate candles (#384).

Each registered strategy and indicator entry point runs over each case in
tests/fixtures/degenerate_candles.py. It must not raise, must not emit a
RuntimeWarning (division by zero, invalid value), and a strategy must return
a skip (None) or a well-formed signal.
"""

from __future__ import annotations

import logging
import warnings

import pytest

from ta_bot.core.indicators import Indicators
from ta_bot.core.signal_engine import SignalEngine
from tests.fixtures.degenerate_candles import DEGENERATE_CANDLE_SETS

CASE_IDS = [name for name, _ in DEGENERATE_CANDLE_SETS]
FRAMES = dict(DEGENERATE_CANDLE_SETS)
ENGINE = SignalEngine()
INDICATORS = (
    "rsi",
    "macd",
    "adx",
    "atr",
    "vwap",
    "bollinger_bands",
    "volume_sma",
    "price_range",
    "candle_wick_ratio",
    "is_inside_candle",
    "is_outside_candle",
)


@pytest.fixture(autouse=True)
def _quiet_logs():
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


@pytest.mark.parametrize("case", CASE_IDS)
@pytest.mark.parametrize("name", sorted(ENGINE.strategies))
def test_strategy_skips_degenerate_candles(name, case):
    df = FRAMES[case].copy()
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        indicators = ENGINE._calculate_indicators(df)
        metadata = {**indicators, "symbol": "TESTUSDT", "timeframe": "5m"}
        signal = ENGINE.strategies[name].analyze(df, metadata)

    assert signal is None or signal.action in ("buy", "sell", "hold")


@pytest.mark.parametrize("case", CASE_IDS)
@pytest.mark.parametrize("indicator", INDICATORS)
def test_indicator_survives_degenerate_candles(indicator, case):
    df = FRAMES[case].copy()
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        result = getattr(Indicators, indicator)(df)

    assert result is not None
