from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from ta_bot.core.signal_engine import SignalEngine
from ta_bot.models.signal import Signal


class _AlwaysBuy:
    def analyze(self, df, metadata):
        close = float(df["close"].iloc[-1])
        return Signal(
            strategy_id="test_strategy",
            symbol=metadata["symbol"],
            action="buy",
            confidence=0.8,
            current_price=close,
            price=close,
            timeframe=metadata["timeframe"],
            stop_loss=close - 1,
            take_profit=close + 2,
            metadata={"entry_price": close + 10},
        )


def _candles(last_open: datetime) -> pd.DataFrame:
    timestamps = [last_open - timedelta(minutes=5), last_open]
    return pd.DataFrame(
        {
            "timestamp": timestamps,
            "open": [99.0, 100.0],
            "high": [101.0, 102.0],
            "low": [98.0, 99.0],
            "close": [100.0, 101.0],
            "volume": [10.0, 12.0],
        }
    )


def _engine() -> SignalEngine:
    engine = SignalEngine(dedupe_cache_size=8)
    engine.strategies = {"test_strategy": _AlwaysBuy()}
    return engine


def test_same_closed_bar_is_emitted_once_and_is_bar_anchored():
    last_open = datetime.now(UTC) - timedelta(minutes=10)
    engine = _engine()
    candles = _candles(last_open)

    first = engine.analyze_candles(candles, "BTCUSDT", "5m")
    second = engine.analyze_candles(candles, "BTCUSDT", "5m")

    assert len(first) == 1
    assert second == []
    assert first[0].bar_open_time == last_open
    assert first[0].bar_close_time == last_open + timedelta(minutes=5)
    assert first[0].metadata["entry_price"] == 101.0
    assert first[0].metadata["reference_price"] == 111.0
    assert len(first[0].signal_key) == 40


def test_forming_last_bar_is_not_used():
    engine = _engine()
    assert (
        engine.analyze_candles(
            _candles(datetime.now(UTC) - timedelta(minutes=2)), "BTCUSDT", "5m"
        )
        == []
    )


def test_bar_times_reject_naive_datetimes():
    with pytest.raises(ValueError):
        Signal(
            strategy_id="test",
            symbol="BTCUSDT",
            action="buy",
            confidence=0.8,
            current_price=100,
            price=100,
            bar_open_time=datetime(2026, 1, 1),
        )
    assert True


def test_restart_reemits_same_deterministic_key():
    last_open = datetime.now(UTC) - timedelta(minutes=10)
    first = _engine().analyze_candles(_candles(last_open), "BTCUSDT", "5m")[0]
    second = _engine().analyze_candles(_candles(last_open), "BTCUSDT", "5m")[0]
    assert first.signal_key == second.signal_key
    assert first.to_dict()["bar_open_time"] == second.to_dict()["bar_open_time"]


def _atr_candles(last_open: datetime, n: int = 40) -> pd.DataFrame:
    stamps = [last_open - timedelta(minutes=5 * (n - 1 - i)) for i in range(n)]
    base = [100.0 + (i % 5) for i in range(n)]
    return pd.DataFrame(
        {
            "timestamp": stamps,
            "open": base,
            "high": [b + 2 for b in base],
            "low": [b - 2 for b in base],
            "close": [b + 0.5 for b in base],
            "volume": [10.0] * n,
        }
    )


def test_signal_stores_entry_ref_price_and_atr():
    candles = _atr_candles(datetime.now(UTC) - timedelta(minutes=10))
    signals = _engine().analyze_candles(candles, "BTCUSDT", "5m")

    assert len(signals) == 1
    sig = signals[0]
    expected_atr = float(SignalEngine().indicators.atr(candles).iloc[-1])
    assert sig.entry_ref_price == float(candles["close"].iloc[-1])
    assert sig.metadata["atr"] == pytest.approx(expected_atr)
    assert expected_atr > 0
    assert sig.to_dict()["entry_ref_price"] == sig.entry_ref_price


def test_signal_without_finite_atr_has_no_atr_key():
    # 2 candles: ATR(14) is NaN
    signals = _engine().analyze_candles(
        _candles(datetime.now(UTC) - timedelta(minutes=10)), "BTCUSDT", "5m"
    )

    assert len(signals) == 1
    assert "atr" not in signals[0].metadata
    assert signals[0].entry_ref_price == 101.0


@pytest.mark.parametrize(
    "bad", [None, float("nan"), float("inf"), pd.Series(dtype=float)]
)
def test_last_finite_atr_rejects_missing_values(bad):
    assert SignalEngine._last_finite_atr({"atr": bad}) is None
    assert SignalEngine._last_finite_atr({}) is None


def test_to_dict_has_entry_ref_price_for_legacy_signal():
    sig = Signal(
        strategy_id="s",
        symbol="BTCUSDT",
        action="buy",
        confidence=0.5,
        current_price=1.0,
        price=1.0,
    )
    assert sig.to_dict()["entry_ref_price"] is None
