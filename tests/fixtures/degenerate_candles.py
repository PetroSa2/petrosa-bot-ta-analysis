"""Canonical degenerate candle sets, aligned with data-manager's fixture (#384).

Each case is a (name, frame) pair. Frames use the OHLCV columns and a
DatetimeIndex, the shape the signal engine receives.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

_COLUMNS = ["open", "high", "low", "close", "volume"]


def _frame(rows: list[tuple[float, ...]]) -> pd.DataFrame:
    return pd.DataFrame(
        rows,
        columns=_COLUMNS,
        index=pd.date_range("2026-01-01", periods=len(rows), freq="5min"),
    )


def _series(bars: int = 260) -> pd.DataFrame:
    """A well-formed rising series that the cases below corrupt."""
    close = 100 + np.arange(bars) * 0.1 + np.sin(np.arange(bars)) * 0.5
    return pd.DataFrame(
        {
            "open": close - 0.1,
            "high": close + 0.5,
            "low": close - 0.5,
            "close": close,
            "volume": np.full(bars, 10.0),
        },
        index=pd.date_range("2026-01-01", periods=bars, freq="5min"),
    )


def _zero_close_last() -> pd.DataFrame:
    df = _series()
    df.iloc[-1, df.columns.get_indexer(["close"])] = 0.0
    return df


def _nan_last() -> pd.DataFrame:
    df = _series()
    df.iloc[-3:, :] = np.nan
    return df


def _missing_volume() -> pd.DataFrame:
    df = _series()
    df["volume"] = np.nan
    return df


def _equal_high_low() -> pd.DataFrame:
    df = _series()
    df["high"] = df["close"]
    df["low"] = df["close"]
    df["open"] = df["close"]
    return df


DEGENERATE_CANDLE_SETS = (
    ("single_flat_bar", _frame([(100.0, 100.0, 100.0, 100.0, 10.0)])),
    ("single_zero_priced_bar", _frame([(1.0, 2.0, 0.0, 1.0, 10.0)])),
    ("all_zero_window", _frame([(0.0, 0.0, 0.0, 0.0, 0.0)] * 260)),
    ("all_flat_window", _frame([(100.0, 100.0, 100.0, 100.0, 10.0)] * 260)),
    ("all_flat_zero_volume", _frame([(100.0, 100.0, 100.0, 100.0, 0.0)] * 260)),
    (
        "short_series",
        _frame(
            [
                (100.0, 101.0, 99.0, 100.5, 10.0),
                (100.5, 101.5, 100.0, 101.0, 11.0),
            ]
        ),
    ),
    ("zero_close_last_bar", _zero_close_last()),
    ("nan_last_bars", _nan_last()),
    ("missing_volume", _missing_volume()),
    ("equal_high_low", _equal_high_low()),
)
