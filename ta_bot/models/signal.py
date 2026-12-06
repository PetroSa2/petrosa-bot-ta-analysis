"""
Standardized Signal data model for trading signals.
Aligned with petrosa-cio contracts.
"""

import math
import uuid
from datetime import datetime

try:
    from datetime import UTC
except ImportError:
    from datetime import timezone

    UTC = timezone.utc  # noqa: UP017
try:
    from enum import StrEnum
except ImportError:
    from enum import Enum

    class StrEnum(str, Enum):
        def __str__(self):
            return str(self.value)


from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class SignalType(StrEnum):
    """Signal types for trading actions"""

    BUY = "buy"
    SELL = "sell"
    HOLD = "hold"
    CLOSE = "close"


class SignalStrength(StrEnum):
    """Signal strength levels"""

    WEAK = "weak"
    MEDIUM = "medium"
    STRONG = "strong"
    EXTREME = "extreme"


class StrategyMode(StrEnum):
    """Strategy processing modes"""

    DETERMINISTIC = "deterministic"
    ML_LIGHT = "ml_light"
    LLM_REASONING = "llm_reasoning"


class OrderType(StrEnum):
    """Supported order types"""

    MARKET = "market"
    LIMIT = "limit"
    STOP = "stop"
    STOP_LIMIT = "stop_limit"
    TAKE_PROFIT = "take_profit"
    TAKE_PROFIT_LIMIT = "take_profit_limit"


class TimeInForce(StrEnum):
    """Order time in force options"""

    GTC = "GTC"
    IOC = "IOC"
    FOK = "FOK"
    GTX = "GTX"


def _sanitize_value(value: Any) -> Any:
    """
    Recursively sanitize values for JSON serialization.
    Handles floats (NaN/Inf), nested structures, and non-native scalar types (e.g., NumPy).
    """
    # 1. Handle NumPy scalars and other objects with .item() (converts to native Python types)
    # This must come BEFORE float/int checks because some numpy types inherit from them
    # but are still not JSON serializable by standard json.dumps.
    if hasattr(value, "item") and callable(getattr(value, "item", None)):
        try:
            item = value.item()
            # If item() returns the same object, avoid infinite recursion
            if item is not value:
                return _sanitize_value(item)
        except (TypeError, ValueError):
            pass

    # 2. Handle specialized numeric cases (NaN, Inf)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return float(value)  # Cast to native float to be safe

    # 3. Handle nested structures
    if isinstance(value, dict):
        return {str(k): _sanitize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_sanitize_value(v) for v in value]

    # 4. Handle Pydantic models if they somehow reached here
    if hasattr(value, "model_dump") and callable(getattr(value, "model_dump", None)):
        return _sanitize_value(value.model_dump())

    return value


class Signal(BaseModel):
    """Enhanced trading signal aligned with Trade Engine format."""

    # Core signal information
    strategy_id: str = Field(
        ..., min_length=1, description="Unique identifier for the strategy"
    )
    symbol: str = Field(..., min_length=3, description="Trading symbol (e.g., BTCUSDT)")
    action: Literal["buy", "sell", "hold", "close"] = Field(
        ..., description="Trading action"
    )
    confidence: float = Field(..., ge=0, le=1, description="Signal confidence (0-1)")
    current_price: float = Field(..., description="Current market price")
    price: float = Field(..., description="Signal price/execution price")

    # Optional fields with defaults
    strategy_mode: StrategyMode = Field(
        StrategyMode.DETERMINISTIC, description="Processing mode"
    )
    strength: SignalStrength = Field(
        SignalStrength.MEDIUM, description="Signal strength level"
    )
    quantity: float = Field(0.0, description="Signal quantity")
    source: str = Field("ta_bot", description="Signal source")
    strategy: str = Field("", description="Strategy name")
    metadata: dict[str, Any] = Field(default_factory=dict, description="Metadata")
    timeframe: str = Field("15m", description="Timeframe")
    order_type: OrderType = Field(OrderType.MARKET, description="Order type")
    time_in_force: TimeInForce = Field(TimeInForce.GTC, description="Time in force")
    position_size_pct: float | None = Field(None, ge=0, le=1)
    stop_loss: float | None = Field(None, description="Stop loss price")
    stop_loss_pct: float | None = Field(None, ge=0, le=1)
    take_profit: float | None = Field(None, description="Take profit price")
    take_profit_pct: float | None = Field(None, ge=0, le=1)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))

    # Point-in-time replay contract.  These are optional for consumers that
    # still construct legacy signals, but every signal emitted by SignalEngine
    # populates them.
    bar_open_time: datetime | None = Field(
        None, description="UTC open time of the closed candle used for analysis"
    )
    bar_close_time: datetime | None = Field(
        None, description="UTC close time of the closed candle used for analysis"
    )
    signal_key: str | None = Field(
        None, description="Deterministic idempotency key for this strategy/bar"
    )
    entry_ref_price: float | None = Field(
        None, description="Close of the signal bar, stored for later stop analysis"
    )

    # FR52 / P1.5-AC1 (#251) — content-addressable max-leverage opinion
    # carried from the producer to CIO. `None` (not 0) means "no
    # recommendation — CIO picks from strategy/portfolio defaults".
    # `ge=1` rejects 0 explicitly as a sentinel. CIO arbitration logic
    # against portfolio aggregates ships in a separate child story.
    recommended_leverage: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Max leverage multiplier the producer's characterization supports. "
            "None = no recommendation."
        ),
    )

    # Traceability: intent_id generated per signal, carried through to CIO
    intent_id: str = Field(
        default_factory=lambda: uuid.uuid4().hex,
        description="uuid4 hex string uniquely identifying this intent; generated at publish time",
    )

    # Add legacy/compatibility fields
    signal_id: str | None = Field(None, description="Compatibility with contracts")

    @field_validator("timestamp", mode="before")
    @classmethod
    def validate_timestamp(cls, v: Any) -> datetime:
        """Ensure timestamp is valid datetime."""
        if isinstance(v, str):
            try:
                return datetime.fromisoformat(v)
            except ValueError:
                return datetime.now(UTC)
        if isinstance(v, (int, float)):
            return datetime.fromtimestamp(v, UTC)
        return v or datetime.now(UTC)

    @field_validator("bar_open_time", "bar_close_time", mode="before")
    @classmethod
    def validate_bar_time(cls, v: Any) -> datetime | None:
        """Accept epoch milliseconds or aware ISO datetimes, never naive times."""
        if v is None:
            return None
        if isinstance(v, (int, float)):
            return datetime.fromtimestamp(v / 1000, UTC)
        if isinstance(v, str):
            try:
                v = datetime.fromisoformat(v.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError(
                    "bar times must be UTC epoch milliseconds or ISO strings"
                ) from exc
        if not isinstance(v, datetime) or v.tzinfo is None or v.utcoffset() is None:
            raise ValueError("bar times must be timezone-aware")
        return v.astimezone(UTC)

    def to_dict(self) -> dict[str, Any]:
        """Convert signal to dictionary for backward compatibility."""
        # Use model_dump for Pydantic V2
        data = self.model_dump()

        # Convert datetime to ISO string
        if isinstance(data.get("timestamp"), datetime):
            data["timestamp"] = data["timestamp"].isoformat()
        for field_name in ("bar_open_time", "bar_close_time"):
            if isinstance(data.get(field_name), datetime):
                data[field_name] = data[field_name].isoformat()
        # Keep legacy manually-created signals compatible with strict consumers;
        # emitted, anchored signals always retain all three contract fields.
        if self.bar_open_time is None:
            data.pop("bar_open_time", None)
            data.pop("bar_close_time", None)
            data.pop("signal_key", None)

        # Ensure strategy is set if empty
        if not data.get("strategy"):
            data["strategy"] = self.strategy_id

        # Deep sanitization for NaN/Inf/JSON compatibility
        return _sanitize_value(data)

    def validate(self, strict_risk: bool = False) -> bool:
        """Alias for validate_signal for backward compatibility."""
        return self.validate_signal(strict_risk=strict_risk)

    def validate_signal(self, strict_risk: bool = False) -> bool:
        """
        Validate signal data.
        Note: validate() is provided as an alias for legacy callers.
        """
        if not (
            math.isfinite(self.current_price)
            and math.isfinite(self.price)
            and self.current_price > 0
            and self.price > 0
        ):
            return False

        if strict_risk and self.action in ["buy", "sell"]:
            if self.stop_loss is None or self.take_profit is None:
                return False
            if not (
                math.isfinite(self.stop_loss)
                and math.isfinite(self.take_profit)
                and self.stop_loss > 0
                and self.take_profit > 0
            ):
                return False

        return True

    model_config = {"protected_namespaces": ()}
