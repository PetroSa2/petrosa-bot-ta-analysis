"""
Signal engine that coordinates all trading strategies.
"""

import hashlib
import json
import logging
import math
import os
import time
from collections import Counter, OrderedDict
from datetime import UTC, datetime, timedelta
from typing import Any, Optional

import pandas as pd
from petrosa_otel import get_meter, get_tracer
from prometheus_client import Counter as PrometheusCounter

from ta_bot.core.indicators import Indicators
from ta_bot.models.signal import Signal, SignalStrength, SignalType
from ta_bot.strategies.band_fade_reversal import BandFadeReversalStrategy

# Additional Quantzed-adapted strategies
from ta_bot.strategies.bear_trap_buy import BearTrapBuyStrategy
from ta_bot.strategies.bear_trap_sell import BearTrapSellStrategy

# Quantzed-adapted strategies
from ta_bot.strategies.bollinger_breakout_signals import (
    BollingerBreakoutSignalsStrategy,
)
from ta_bot.strategies.bollinger_squeeze_alert import BollingerSqueezeAlertStrategy
from ta_bot.strategies.defaults import get_strategy_defaults
from ta_bot.strategies.divergence_trap import DivergenceTrapStrategy
from ta_bot.strategies.doji_reversal import DojiReversalStrategy
from ta_bot.strategies.ema_alignment_bearish import EMAAlignmentBearishStrategy
from ta_bot.strategies.ema_alignment_bullish import EMAAlignmentBullishStrategy
from ta_bot.strategies.ema_momentum_reversal import EMAMomentumReversalStrategy
from ta_bot.strategies.ema_pullback_continuation import EMAPullbackContinuationStrategy
from ta_bot.strategies.ema_slope_reversal_sell import EMASlopeReversalSellStrategy
from ta_bot.strategies.fox_trap_reversal import FoxTrapReversalStrategy
from ta_bot.strategies.golden_trend_sync import GoldenTrendSyncStrategy
from ta_bot.strategies.hammer_reversal_pattern import HammerReversalPatternStrategy
from ta_bot.strategies.ichimoku_cloud_momentum import IchimokuCloudMomentumStrategy
from ta_bot.strategies.inside_bar_breakout import InsideBarBreakoutStrategy
from ta_bot.strategies.inside_bar_sell import InsideBarSellStrategy
from ta_bot.strategies.liquidity_grab_reversal import LiquidityGrabReversalStrategy
from ta_bot.strategies.mean_reversion_scalper import MeanReversionScalperStrategy
from ta_bot.strategies.minervini_trend_template import MinerviniTrendTemplateStrategy
from ta_bot.strategies.momentum_pulse import MomentumPulseStrategy
from ta_bot.strategies.multi_timeframe_trend_continuation import (
    MultiTimeframeTrendContinuationStrategy,
)
from ta_bot.strategies.order_flow_imbalance import OrderFlowImbalanceStrategy
from ta_bot.strategies.range_break_pop import RangeBreakPopStrategy
from ta_bot.strategies.rsi_extreme_reversal import RSIExtremeReversalStrategy
from ta_bot.strategies.shooting_star_reversal import ShootingStarReversalStrategy
from ta_bot.strategies.volume_surge_breakout import VolumeSurgeBreakoutStrategy

logger = logging.getLogger(__name__)

SIGNALS_SUPPRESSED = PrometheusCounter(
    "ta_signals_suppressed",
    "Signals suppressed by the in-memory idempotency guard",
    ["reason"],
)

# Get tracer for manual spans
tracer = get_tracer("ta_bot.core.signal_engine")


class SignalEngine:
    """Main signal engine that coordinates all trading strategies."""

    def __init__(self, dedupe_cache_size: int | None = None):
        """Initialize the signal engine with all strategies."""
        self.strategies = {
            # Original Petrosa strategies
            "momentum_pulse": MomentumPulseStrategy(),
            "band_fade_reversal": BandFadeReversalStrategy(),
            "golden_trend_sync": GoldenTrendSyncStrategy(),
            "range_break_pop": RangeBreakPopStrategy(),
            "divergence_trap": DivergenceTrapStrategy(),
            "volume_surge_breakout": VolumeSurgeBreakoutStrategy(),
            "mean_reversion_scalper": MeanReversionScalperStrategy(),
            "ichimoku_cloud_momentum": IchimokuCloudMomentumStrategy(),
            "liquidity_grab_reversal": LiquidityGrabReversalStrategy(),
            "multi_timeframe_trend_continuation": MultiTimeframeTrendContinuationStrategy(),
            "order_flow_imbalance": OrderFlowImbalanceStrategy(),
            # Quantzed-adapted strategies
            "ema_alignment_bullish": EMAAlignmentBullishStrategy(),
            "bollinger_squeeze_alert": BollingerSqueezeAlertStrategy(),
            "bollinger_breakout_signals": BollingerBreakoutSignalsStrategy(),
            "rsi_extreme_reversal": RSIExtremeReversalStrategy(),
            "inside_bar_breakout": InsideBarBreakoutStrategy(),
            "ema_pullback_continuation": EMAPullbackContinuationStrategy(),
            "ema_momentum_reversal": EMAMomentumReversalStrategy(),
            "fox_trap_reversal": FoxTrapReversalStrategy(),
            "hammer_reversal_pattern": HammerReversalPatternStrategy(),
            # Additional Quantzed-adapted strategies
            "bear_trap_buy": BearTrapBuyStrategy(),
            "inside_bar_sell": InsideBarSellStrategy(),
            "shooting_star_reversal": ShootingStarReversalStrategy(),
            "doji_reversal": DojiReversalStrategy(),
            "ema_alignment_bearish": EMAAlignmentBearishStrategy(),
            "ema_slope_reversal_sell": EMASlopeReversalSellStrategy(),
            "minervini_trend_template": MinerviniTrendTemplateStrategy(),
            "bear_trap_sell": BearTrapSellStrategy(),
        }
        self.indicators = Indicators()
        self._cycle_outcomes: Counter[str] = Counter()
        self._signals_by_strategy_outcome: Counter[tuple[str, str]] = Counter()
        self._cycle_latencies_seconds: list[float] = []
        self._dedupe_cache_size = max(
            1,
            dedupe_cache_size
            if dedupe_cache_size is not None
            else int(os.getenv("SIGNAL_DEDUPE_CACHE_SIZE", "10000")),
        )
        self._seen_signal_keys: OrderedDict[str, None] = OrderedDict()

        # Initialize OpenTelemetry metrics
        meter = get_meter("ta_bot.core.signal_engine")

        # TA signal metrics use only bounded catalog labels.
        self.signal_counter = meter.create_counter(
            name="petrosa_ta_signals_total",
            description="Number of trading signals generated",
            unit="1",
        )

        # Histogram for signal processing latency
        self.signal_latency = meter.create_histogram(
            name="petrosa_ta_cycle_duration_seconds",
            description="Signal processing duration",
            unit="s",
        )

        # Counter for strategies run per analysis cycle
        self.strategies_run_counter = meter.create_counter(
            name="petrosa_ta_cycles_total",
            description="Number of TA analysis cycles",
            unit="1",
        )

        # Counter for strategy execution count
        self.strategy_execution_counter = meter.create_counter(
            name="ta_bot.strategy.executions",
            description="Number of strategy executions (successful and failed)",
            unit="1",
        )

    def analyze_candles(
        self,
        df: pd.DataFrame,
        symbol: str,
        period: str,
        enabled_strategies: list[str] | None = None,
        min_confidence: float | None = None,
        max_confidence: float | None = None,
        strategy_configs: dict[str, dict[str, Any]] | None = None,
    ) -> list[Signal]:
        """
        Analyze candle data and generate trading signals.

        Args:
            df: DataFrame with OHLCV data
            symbol: Trading symbol (e.g., 'BTCUSDT')
            period: Timeframe (e.g., '5m', '15m')
            enabled_strategies: Strategy IDs to run. An empty list runs none; None (no
                list given) runs every strategy.
            min_confidence: Optional minimum confidence threshold for signals
            max_confidence: Optional maximum confidence threshold for signals
            strategy_configs: Optional per-strategy resolved configuration, keyed by
                strategy_id, in the same shape `StrategyConfigManager.get_config()`
                returns (`{"parameters": {...}, "version": ..., "source": ...,
                "is_override": ...}`). Callers (e.g. `NATSListener`) resolve this
                asynchronously *before* invoking `analyze_candles` (which itself runs
                synchronously inside a thread-pool executor and must never perform
                I/O). Per #283: any strategy_id missing from this dict — including
                when the dict itself is None because no StrategyConfigManager is
                wired yet — falls back to `defaults.py` via
                `ta_bot.strategies.defaults.get_strategy_defaults`, so a missing/failed
                resolution is always a safe no-op, never a behavior change or a raise.

        Returns:
            List of trading signals
        """
        with tracer.start_as_current_span("analyze_candles") as span:
            # Add attributes to span
            span.set_attribute("symbol", symbol)
            span.set_attribute("timeframe", period)
            span.set_attribute("candle_count", len(df) if df is not None else 0)
            if enabled_strategies is not None:
                span.set_attribute("enabled_strategies_count", len(enabled_strategies))
            if min_confidence is not None:
                span.set_attribute("min_confidence", min_confidence)
            if max_confidence is not None:
                span.set_attribute("max_confidence", max_confidence)

            # Start timing for latency metric
            start_time = time.time()

            if df is None or len(df) == 0:
                logger.debug("No candle data provided for analysis")
                self._cycle_outcomes["no_data"] += 1
                span.set_attribute("result", "no_data")
                return []

            logger.debug("Starting signal analysis")
            logger.debug("Candle data received", extra={"candle_count": len(df)})

            # Calculate all technical indicators
            indicators = self._calculate_indicators(df)
            logger.debug(
                "Calculated technical indicators", extra={"count": len(indicators)}
            )

            # Get current price from the latest candle
            current_price = float(df["close"].iloc[-1])
            logger.debug("Current price available")
            span.set_attribute("current_price", current_price)

            # Determine which strategies to run
            strategies_to_run = self.strategies
            if enabled_strategies is not None:
                # Filter to only enabled strategies
                strategies_to_run = {
                    name: strategy
                    for name, strategy in self.strategies.items()
                    if name in enabled_strategies
                }
                logger.info(
                    f"Running {len(strategies_to_run)} enabled strategies (out of {len(self.strategies)} total)"
                )
            else:
                logger.debug(
                    "Running all strategies", extra={"count": len(strategies_to_run)}
                )

            span.set_attribute("strategies_count", len(strategies_to_run))

            # Record strategies run count for this analysis cycle
            self.strategies_run_counter.add(1, {"strategy": "all"})

            signals = []

            # Run each strategy
            for strategy_name, strategy in strategies_to_run.items():
                logger.debug("Running strategy", extra={"strategy": strategy_name})
                signal = self._run_strategy(
                    strategy,
                    strategy_name,
                    df,
                    symbol,
                    period,
                    indicators,
                    current_price,
                    strategy_configs,
                )
                if signal:
                    # Apply confidence filtering if specified
                    if (
                        min_confidence is not None
                        and signal.confidence < min_confidence
                    ):
                        logger.debug("Signal filtered by minimum confidence")
                        continue
                    if (
                        max_confidence is not None
                        and signal.confidence > max_confidence
                    ):
                        logger.debug("Signal filtered by maximum confidence")
                        continue

                    signal = self._anchor_signal(
                        signal,
                        df,
                        symbol,
                        period,
                        strategy_configs.get(strategy_name)
                        if strategy_configs
                        else None,
                    )
                    if signal is None:
                        continue

                    signals.append(signal)
                    logger.info(
                        f"✅ {strategy_name}: SIGNAL GENERATED - {signal.action} with {signal.confidence:.2f} confidence"
                    )

                    # Record signal generation metric
                    self.signal_counter.add(
                        1,
                        {
                            "strategy": strategy_name,
                            "outcome": "generated",
                            "reason": "strategy_signal",
                        },
                    )
                else:
                    logger.debug("No signal; strategy conditions not met")

            # Calculate processing duration
            duration_ms = (time.time() - start_time) * 1000

            # Record processing latency metric
            self.signal_latency.record(
                duration_ms / 1000,
                {"strategy": "all"},
            )

            # Add final span attributes
            span.set_attribute("signals_generated", len(signals))
            span.set_attribute("processing_duration_ms", duration_ms)

            logger.info(
                "TA analysis cycle complete", extra={"signal_count": len(signals)}
            )
            self._cycle_latencies_seconds.append(duration_ms / 1000)
            self._cycle_outcomes["generated" if signals else "no_signal"] += 1
            return signals

    def metrics_summary(self) -> dict[str, Any]:
        """Return bounded fields for the periodic SUMMARY record."""
        values = sorted(self._cycle_latencies_seconds)

        def percentile(ratio: float) -> float:
            if not values:
                return 0.0
            return round(
                values[min(len(values) - 1, int((len(values) - 1) * ratio))], 6
            )

        return {
            "signals_by_strategy_outcome": {
                f"{strategy}:{outcome}": count
                for (
                    strategy,
                    outcome,
                ), count in self._signals_by_strategy_outcome.items()
            },
            "signals_by_outcome": dict(self._cycle_outcomes),
            "cycles": len(values),
            "latency_seconds": {"p50": percentile(0.5), "p95": percentile(0.95)},
        }

    def _anchor_signal(
        self,
        signal: Signal,
        df: pd.DataFrame,
        symbol: str,
        period: str,
        strategy_config: dict[str, Any] | None,
    ) -> Signal | None:
        """Attach the closed-bar contract and suppress duplicate evaluations."""
        signal.entry_ref_price = float(df["close"].iloc[-1])
        bar_open = self._last_bar_open(df)
        interval = self._timeframe_delta(period)
        if bar_open is None or interval is None:
            # Never drop a signal because the anchor cannot be computed (petrosa-bot-ta-analysis#364): publish it
            # without the closed-bar contract (no bar times, no signal key, so no per-bar dedupe) and say why.
            logger.warning(
                "Publishing signal without a bar anchor: strategy=%s symbol=%s period=%r bar_open=%s "
                "interval=%s index_type=%s index_tz=%s columns=%s last_timestamp=%r",
                signal.strategy_id,
                symbol,
                period,
                bar_open,
                interval,
                type(df.index).__name__,
                getattr(df.index, "tz", None),
                list(df.columns)[:10],
                self._last_timestamp_repr(df),
            )
            return signal
        bar_close = bar_open + interval
        if bar_close > datetime.now(UTC):
            logger.info("Skipping signal from still-forming candle at %s", bar_open)
            return None

        params = (strategy_config or {}).get("parameters", {})
        params_json = json.dumps(
            params, sort_keys=True, separators=(",", ":"), default=str
        )
        params_hash = hashlib.sha1(
            params_json.encode(), usedforsecurity=False
        ).hexdigest()
        bar_open_ms = int(bar_open.timestamp() * 1000)
        key_material = "|".join(
            (
                signal.strategy_id,
                symbol,
                period,
                signal.action,
                str(bar_open_ms),
                params_hash,
            )
        )
        signal_key = hashlib.sha1(
            key_material.encode(), usedforsecurity=False
        ).hexdigest()
        if signal_key in self._seen_signal_keys:
            self._seen_signal_keys.move_to_end(signal_key)
            SIGNALS_SUPPRESSED.labels(reason="duplicate_bar").inc()
            return None
        self._seen_signal_keys[signal_key] = None
        self._seen_signal_keys.move_to_end(signal_key)
        while len(self._seen_signal_keys) > self._dedupe_cache_size:
            self._seen_signal_keys.popitem(last=False)

        signal.bar_open_time = bar_open
        signal.bar_close_time = bar_close
        signal.signal_key = signal_key
        close_price = float(df["close"].iloc[-1])
        if signal.metadata is None:
            signal.metadata = {}
        if "entry_price" in signal.metadata:
            signal.metadata["reference_price"] = signal.metadata.pop("entry_price")
        signal.metadata["entry_price"] = close_price
        return signal

    @staticmethod
    def _last_timestamp_repr(df: pd.DataFrame) -> Any:
        """The last candle timestamp as the frame holds it, for the warning (never raises)."""
        try:
            return (
                df.index[-1]
                if isinstance(df.index, pd.DatetimeIndex)
                else df["timestamp"].iloc[-1]
            )
        except Exception:
            return None

    @staticmethod
    def _last_bar_open(df: pd.DataFrame) -> datetime | None:
        """Read the latest candle open from either an index or timestamp column, as an aware UTC datetime.

        data-manager serves candle timestamps as ISO strings **without** a timezone (``2026-10-08T00:30:00``),
        which are UTC; ``data_manager_client`` turns them into a naive DatetimeIndex. A naive timestamp is
        therefore UTC (treating it as unknown dropped every signal, petrosa-bot-ta-analysis#364).
        """
        try:
            value = (
                df.index[-1]
                if isinstance(df.index, pd.DatetimeIndex)
                else df["timestamp"].iloc[-1]
            )
            timestamp = pd.Timestamp(value)
        except (KeyError, IndexError, ValueError, TypeError):
            return None
        if pd.isna(timestamp):
            return None
        if timestamp.tzinfo is None:
            timestamp = timestamp.tz_localize("UTC")
        return timestamp.to_pydatetime().astimezone(UTC)

    @staticmethod
    def _timeframe_delta(period: str) -> timedelta | None:
        units = {"m": 60, "h": 3600, "d": 86400}
        if not period or period[-1] not in units:
            return None
        try:
            return timedelta(seconds=int(period[:-1]) * units[period[-1]])
        except ValueError:
            return None

    def _calculate_indicators(self, df: pd.DataFrame) -> dict[str, Any]:
        """Calculate all technical indicators for the dataframe."""
        indicators = {}

        # Basic indicators
        indicators["rsi"] = self.indicators.rsi(df)
        (
            indicators["macd"],
            indicators["macd_signal"],
            indicators["macd_hist"],
        ) = self.indicators.macd(df)
        indicators["adx"] = self.indicators.adx(df)
        indicators["atr"] = self.indicators.atr(df)
        indicators["vwap"] = self.indicators.vwap(df)

        # EMAs
        indicators["ema21"] = self.indicators.ema(df, 21)
        indicators["ema50"] = self.indicators.ema(df, 50)
        indicators["ema200"] = self.indicators.ema(df, 200)

        # Bollinger Bands
        (
            indicators["bb_lower"],
            indicators["bb_middle"],
            indicators["bb_upper"],
        ) = self.indicators.bollinger_bands(df)

        # Volume indicators
        indicators["volume_sma"] = self.indicators.volume_sma(df)

        # Candle analysis
        indicators["wick_ratio"] = self.indicators.candle_wick_ratio(df)

        return indicators

    @staticmethod
    def _last_finite_atr(indicators: dict[str, Any]) -> float | None:
        """Last ATR(14) value of the signal bar, or None when missing or not finite."""
        atr = indicators.get("atr")
        if atr is None:
            return None
        try:
            value = float(atr.iloc[-1]) if isinstance(atr, pd.Series) else float(atr)
        except (TypeError, ValueError, IndexError):
            return None
        return value if math.isfinite(value) else None

    def _run_strategy(
        self,
        strategy,
        strategy_name: str,
        df: pd.DataFrame,
        symbol: str,
        period: str,
        indicators: dict[str, Any],
        current_price: float,
        strategy_configs: dict[str, dict[str, Any]] | None = None,
    ) -> Signal | None:
        """Run a single strategy and return signal if valid."""
        with tracer.start_as_current_span("run_strategy") as span:
            # Business context attributes using dot notation for consistency
            span.set_attribute("strategy.name", strategy_name)
            span.set_attribute("symbol", symbol)
            span.set_attribute("timeframe", period)
            span.set_attribute("current_price", current_price)

            try:
                # Prepare metadata for strategy - pass indicators directly.
                # Per #283: resolve and inject this strategy's config under the
                # "config" key so BaseStrategy._get_config() (previously always
                # None, since this key was never set) returns real parameters.
                resolved_config = self._resolve_strategy_config(
                    strategy_name, strategy_configs
                )
                metadata = {
                    **indicators,
                    "symbol": symbol,
                    "timeframe": period,
                    "config": resolved_config,
                }
                # Run strategy analysis
                signal = strategy.analyze(df, metadata)

                # Add signal info to span with dot notation
                if signal:
                    span.set_attribute("signal_generated", True)
                    span.set_attribute("signal.type", signal.action)
                    span.set_attribute("signal.strength", signal.strength.value)
                    span.set_attribute("signal.confidence", signal.confidence)
                else:
                    span.set_attribute("signal_generated", False)

                # Record strategy execution (success)
                self.strategy_execution_counter.add(
                    1,
                    {
                        "strategy": strategy_name,
                        "outcome": "generated" if signal else "no_signal",
                        "reason": "execution",
                    },
                )

                if not signal:
                    logger.debug(
                        "Strategy returned no signal", extra={"strategy": strategy_name}
                    )
                    return None

                # Log strategy-specific details
                logger.debug(
                    "Strategy returned signal", extra={"strategy": strategy_name}
                )
                if signal.metadata:
                    logger.debug("Strategy metadata available")

                # CRITICAL FIX: Ensure all signals have stop_loss and take_profit
                # If strategy didn't set them, calculate using risk management
                if signal.stop_loss is None or signal.take_profit is None:
                    logger.info(
                        f"  {strategy_name}: Calculating missing TP/SL using risk management"
                    )

                    # Map signal action to SignalType for risk management calculation
                    signal_type = (
                        SignalType.BUY if signal.action == "buy" else SignalType.SELL
                    )

                    # Calculate TP/SL based on ATR and price action
                    stop_loss, take_profit = self._calculate_risk_management(
                        current_price, indicators, signal_type
                    )

                    # Update signal with calculated values
                    signal.stop_loss = stop_loss
                    signal.take_profit = take_profit

                    # Also add to metadata for transparency
                    if signal.metadata is None:
                        signal.metadata = {}
                    signal.metadata["stop_loss_calculated"] = True
                    signal.metadata["stop_loss"] = stop_loss
                    signal.metadata["take_profit"] = take_profit

                    logger.info(
                        f"  {strategy_name}: Calculated TP/SL - SL: {stop_loss:.2f}, TP: {take_profit:.2f}"
                    )
                else:
                    logger.info(
                        f"  {strategy_name}: Using strategy-defined TP/SL - SL: {signal.stop_loss:.2f}, TP: {signal.take_profit:.2f}"
                    )

                # Hard Validation for risk parameters
                if not self.validate_risk_parameters(signal):
                    logger.error(
                        f"  {strategy_name}: REJECTED - Missing or invalid risk parameters for {signal.action}"
                    )
                    return None

                # Validate signal
                if not signal.validate_signal(strict_risk=True):
                    logger.warning(
                        f"  {strategy_name}: Invalid signal generated - validation failed"
                    )
                    return None

                atr_value = self._last_finite_atr(indicators)
                if atr_value is not None and signal.action in ("buy", "sell"):
                    if signal.metadata is None:
                        signal.metadata = {}
                    signal.metadata["atr"] = atr_value

                logger.debug("Signal validated", extra={"strategy": strategy_name})
                return signal

            except Exception as e:
                logger.error(f"  {strategy_name}: Error during analysis: {e}")
                span.set_attribute("error", str(e))

                # Record strategy execution (failure)
                self.strategy_execution_counter.add(
                    1,
                    {
                        "strategy": strategy_name,
                        "outcome": "error",
                        "reason": "exception",
                    },
                )
                return None

    def _resolve_strategy_config(
        self,
        strategy_name: str,
        strategy_configs: dict[str, dict[str, Any]] | None,
    ) -> dict[str, Any]:
        """
        Resolve the effective configuration for a single strategy (#283).

        Resolution order (matches `StrategyConfigManager.get_config()`, the
        component responsible for producing `strategy_configs` entries):
            1. symbol-level override
            2. global override
            3. `defaults.py` (`STRATEGY_DEFAULTS`)
            4. hardcoded fallback baked into each strategy's own `else` branch

        This method only ever performs step 3 as I/O-free, synchronous work;
        steps 1-2 are resolved upstream (asynchronously, before this synchronous
        analysis path runs) and handed in via `strategy_configs`. A missing
        Mongo document, a missing `strategy_configs` entry, or `strategy_configs`
        being `None` entirely (no StrategyConfigManager wired) all degrade to the
        exact same `defaults.py` values every strategy was already using before
        #283 — so this can never raise and never changes behavior versus the
        pre-#283 hardcoded literals when nothing is configured.

        Returns:
            A dict shaped like `StrategyConfigManager.get_config()`'s return
            value: `{"parameters": {...}, "version": ..., "source": ...,
            "is_override": ...}`. `parameters` is `{}` for strategy IDs with no
            entry in `STRATEGY_DEFAULTS` either, at which point every strategy's
            own hardcoded `else` branch takes over via `params.get(key, default)`.
        """
        if strategy_configs is not None:
            resolved = strategy_configs.get(strategy_name)
            if resolved is not None:
                return resolved

        return {
            "parameters": get_strategy_defaults(strategy_name),
            "version": 1,
            "source": "default",
            "is_override": False,
        }

    def validate_risk_parameters(self, signal: Signal) -> bool:
        """
        Validate that buy/sell signals have required risk parameters.

        Args:
            signal: The generated signal to validate.

        Returns:
            True if validation passes, False otherwise.
        """
        if signal.action not in ["buy", "sell"]:
            return True

        if signal.stop_loss is None or signal.take_profit is None:
            logger.error(
                f"Validation failed for {signal.strategy_id}: action={signal.action} "
                f"requires stop_loss and take_profit"
            )
            return False

        # Ensure values are positive
        if not (
            math.isfinite(signal.stop_loss)
            and math.isfinite(signal.take_profit)
            and signal.stop_loss > 0
            and signal.take_profit > 0
        ):
            logger.error(
                f"Validation failed for {signal.strategy_id}: risk parameters must be positive. "
                f"SL: {signal.stop_loss}, TP: {signal.take_profit}"
            )
            return False

        return True

    def _calculate_signal_strength(self, confidence: float) -> SignalStrength:
        """Calculate signal strength based on confidence."""
        if confidence >= 0.8:
            return SignalStrength.EXTREME
        elif confidence >= 0.7:
            return SignalStrength.STRONG
        elif confidence >= 0.6:
            return SignalStrength.MEDIUM
        else:
            return SignalStrength.WEAK

    def _calculate_risk_management(
        self, current_price: float, indicators: dict[str, Any], signal_type: SignalType
    ) -> tuple[float | None, float | None]:
        """Calculate stop loss and take profit levels."""
        if not math.isfinite(current_price) or current_price <= 0:
            return None, None

        atr = indicators.get("atr", 0)
        atr_value: float = 0.0

        # Handle case where ATR might be a pandas Series
        if isinstance(atr, pd.Series):
            if atr.empty or len(atr) == 0:
                atr_value = 0.0
            else:
                atr_value = float(atr.iloc[-1]) if not pd.isna(atr.iloc[-1]) else 0.0
        else:
            atr_value = float(atr) if atr is not None else 0.0

        if not math.isfinite(atr_value):
            atr_value = 0.0

        if atr_value <= 0:
            # Default percentages if ATR is not available
            stop_loss_pct = 0.02  # 2%
            take_profit_pct = 0.05  # 5%
        else:
            # Use ATR for dynamic levels
            stop_loss_pct = (atr_value * 2) / current_price  # 2x ATR
            take_profit_pct = (atr_value * 3) / current_price  # 3x ATR

        if signal_type == SignalType.BUY:
            stop_loss = current_price * (1 - stop_loss_pct)
            take_profit = current_price * (1 + take_profit_pct)
        else:  # SELL
            stop_loss = current_price * (1 + stop_loss_pct)
            take_profit = current_price * (1 - take_profit_pct)

        return stop_loss, take_profit
