from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from ta_bot.health import (
    NATS_MESSAGES_PROCESSED,
    TA_ANALYSIS_TARGETED_ERRORS,
    TARGETED_RUNTIME_WARNING,
    TARGETED_ZERO_DIVISION,
)
from ta_bot.services.nats_listener import (
    LATENCY_BUCKETS,
    NATS_CONSUMER_LATENCY,
    NATS_MESSAGE_SIZE,
    SIZE_BUCKETS,
    NATSListener,
)


def test_nats_metric_contract(monkeypatch):
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    listener = NATSListener(
        nats_url="nats://localhost",
        signal_engine=MagicMock(),
        publisher=MagicMock(),
        meter_provider=provider,
    )
    listener.message_size.record(300, listener._nats_metric_attributes("qa.x"))
    listener.consumer_latency.record(0.02, listener._nats_metric_attributes("x"))
    provider.force_flush()
    metrics = reader.get_metrics_data()
    assert metrics is not None
    metrics = metrics.resource_metrics[0].scope_metrics[0].metrics
    by_name = {metric.name: metric for metric in metrics}
    assert set(by_name) == {
        "petrosa_nats_message_size_bytes",
        "petrosa_nats_consumer_latency_seconds",
    }
    assert list(
        by_name["petrosa_nats_message_size_bytes"].data.data_points[0].explicit_bounds
    ) == list(SIZE_BUCKETS)
    assert list(
        by_name["petrosa_nats_consumer_latency_seconds"]
        .data.data_points[0]
        .explicit_bounds
    ) == list(LATENCY_BUCKETS)
    labels = {
        tuple(point.attributes.values())
        for point in by_name["petrosa_nats_message_size_bytes"].data.data_points
    }
    assert ("production", "ta-bot", "qa") in labels
    listener.message_size.record(300, listener._nats_metric_attributes("binance.x"))
    provider.force_flush()
    metrics = reader.get_metrics_data()
    assert metrics is not None
    by_name = {
        metric.name: metric
        for metric in metrics.resource_metrics[0].scope_metrics[0].metrics
    }
    assert ("production", "ta-bot", "production") in {
        tuple(point.attributes.values())
        for point in by_name["petrosa_nats_message_size_bytes"].data.data_points
    }


@pytest.mark.asyncio
async def test_nats_metric_failure_does_not_skip_processing():
    listener = NATSListener(
        nats_url="nats://localhost",
        signal_engine=MagicMock(),
        publisher=MagicMock(),
    )
    with patch.object(
        listener.message_size, "record", side_effect=RuntimeError("metric down")
    ):
        listener._handle_candle_message = AsyncMock()
        message = MagicMock(subject="qa.klines", data=b"{}")

        await listener._record_nats_message(message)

    listener._handle_candle_message.assert_awaited_once_with(message)


@pytest.mark.asyncio
async def test_subscriptions_use_metric_recording_wrapper():
    listener = NATSListener(
        nats_url="nats://localhost",
        signal_engine=MagicMock(),
        publisher=MagicMock(),
    )
    listener.nc.subscribe = AsyncMock()
    listener.nc.publish = AsyncMock()

    await listener._subscribe_to_candle_data()

    assert listener.nc.subscribe.await_count == len(
        listener._resolve_subscription_prefixes()
    )
    for call in listener.nc.subscribe.await_args_list:
        assert call.kwargs["cb"] == listener._record_nats_message


@pytest.mark.asyncio
async def test_latency_metric_records_when_handler_raises():
    import os

    os.environ.pop("OTEL_SDK_DISABLED", None)
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    listener = NATSListener(
        nats_url="nats://localhost",
        signal_engine=MagicMock(),
        publisher=MagicMock(),
        meter_provider=provider,
    )
    listener._handle_candle_message = AsyncMock(
        side_effect=RuntimeError("handler down")
    )
    message = MagicMock(subject="qa.klines", data=b"{}")

    with pytest.raises(RuntimeError, match="handler down"):
        await listener._record_nats_message(message)

    provider.force_flush()
    metrics = reader.get_metrics_data()
    assert metrics is not None
    latency = next(
        metric
        for metric in metrics.resource_metrics[0].scope_metrics[0].metrics
        if metric.name == "petrosa_nats_consumer_latency_seconds"
    )
    assert latency.data.data_points[0].count == 1


def test_health_metrics_emit_new_and_deprecated_candle_keys():
    listener = NATSListener(
        nats_url="nats://localhost",
        signal_engine=MagicMock(),
        publisher=MagicMock(),
    )
    listener._candles_source_healthy = False

    metrics = listener.get_health_metrics()

    assert metrics["candles_source_healthy"] is False
    assert metrics["mysql_healthy"] is False


@pytest.mark.asyncio
async def test_start_connects_data_manager_gateway():
    listener = NATSListener(
        nats_url="nats://localhost",
        signal_engine=MagicMock(),
        publisher=MagicMock(),
    )
    listener.nc.connect = AsyncMock()
    listener.data_manager_gateway.connect = AsyncMock()
    listener.publisher.start = AsyncMock()
    listener._subscribe_to_candle_data = AsyncMock()

    await listener.start()

    listener.data_manager_gateway.connect.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_failed_candle_fetch_marks_data_manager_health_degraded():
    listener = NATSListener(
        nats_url="nats://localhost",
        signal_engine=MagicMock(),
        publisher=MagicMock(),
    )
    listener.data_manager_gateway.fetch_candles = AsyncMock(
        side_effect=RuntimeError("data-manager unavailable")
    )

    await listener._process_symbol_extraction("BTCUSDT", "15m")

    assert listener.get_health_metrics()["candles_source_healthy"] is False


@pytest.mark.asyncio
async def test_successful_candle_fetch_persists_and_publishes_signals():
    signal = MagicMock()
    signal.to_dict.return_value = {"id": "signal-1"}
    listener = NATSListener(
        nats_url="nats://localhost",
        signal_engine=MagicMock(),
        publisher=MagicMock(),
    )
    listener.data_manager_gateway.fetch_candles = AsyncMock(
        return_value=pd.DataFrame({"close": [100.0]})
    )
    listener.data_manager_gateway.persist_signals_batch = AsyncMock(return_value=True)
    listener.signal_engine.analyze_candles.return_value = [signal]
    listener.publisher.publish_signals = AsyncMock()

    await listener._process_symbol_extraction("BTCUSDT", "15m")

    assert listener.get_health_metrics()["candles_source_healthy"] is True
    listener.data_manager_gateway.persist_signals_batch.assert_awaited_once_with(
        [{"id": "signal-1"}]
    )
    listener.publisher.publish_signals.assert_awaited_once_with([signal])


@pytest.mark.asyncio
async def test_analysis_warning_is_recorded_as_targeted_evidence():
    listener = NATSListener(
        nats_url="nats://localhost",
        signal_engine=MagicMock(),
        publisher=MagicMock(),
    )
    listener.data_manager_gateway.fetch_candles = AsyncMock(
        return_value=pd.DataFrame({"close": [100.0]})
    )

    def analyze_with_warning(**_kwargs):
        import warnings

        warnings.warn(
            "invalid value encountered in scalar divide", RuntimeWarning, stacklevel=2
        )
        return []

    listener.signal_engine.analyze_candles.side_effect = analyze_with_warning
    before = TA_ANALYSIS_TARGETED_ERRORS.labels(
        error_type=TARGETED_RUNTIME_WARNING
    )._value.get()

    await listener._process_symbol_extraction("BTCUSDT", "15m")

    after = TA_ANALYSIS_TARGETED_ERRORS.labels(
        error_type=TARGETED_RUNTIME_WARNING
    )._value.get()
    assert after == before + 1


@pytest.mark.asyncio
async def test_analysis_zero_division_is_recorded_and_handled():
    listener = NATSListener(
        nats_url="nats://localhost",
        signal_engine=MagicMock(),
        publisher=MagicMock(),
    )
    listener.data_manager_gateway.fetch_candles = AsyncMock(
        return_value=pd.DataFrame({"close": [100.0]})
    )
    listener.signal_engine.analyze_candles.side_effect = ZeroDivisionError(
        "division by zero"
    )
    before = TA_ANALYSIS_TARGETED_ERRORS.labels(
        error_type=TARGETED_ZERO_DIVISION
    )._value.get()

    await listener._process_symbol_extraction("BTCUSDT", "15m")

    after = TA_ANALYSIS_TARGETED_ERRORS.labels(
        error_type=TARGETED_ZERO_DIVISION
    )._value.get()
    assert after == before + 1


@pytest.mark.asyncio
async def test_candle_message_logs_debug_without_writing_stdout(capsys):
    listener = NATSListener(
        nats_url="nats://localhost",
        signal_engine=MagicMock(),
        publisher=MagicMock(),
    )
    message = MagicMock(subject="binance.extraction.production.klines.BTCUSDT.5m")
    message.data = b"{}"

    with patch("ta_bot.services.nats_listener.logger") as mock_logger:
        before = NATS_MESSAGES_PROCESSED._value.get()
        await listener._handle_candle_message(message)

    assert capsys.readouterr().out == ""
    assert NATS_MESSAGES_PROCESSED._value.get() == before + 1
    mock_logger.debug.assert_called_once_with(
        "NATS message received on %s", message.subject
    )


@pytest.mark.asyncio
async def test_candle_metrics_use_bounded_labels_and_record_boundaries(monkeypatch):
    listener = NATSListener(
        nats_url="nats://localhost",
        signal_engine=MagicMock(),
        publisher=MagicMock(),
        nats_subject_prefix="binance.extraction",
        environment="qa",
        service_name="ta-bot",
    )
    message = MagicMock(subject="qa.klines.BTCUSDT.5m")
    message.data = b"{}"

    with patch("ta_bot.services.nats_listener.logger"):
        with patch.object(NATS_MESSAGE_SIZE, "record") as size_record:
            with patch.object(NATS_CONSUMER_LATENCY, "record") as latency_record:
                await listener._record_nats_message(message)

    attributes = {
        "environment": "qa",
        "service": "ta-bot",
        "nats_subject_family": "qa",
    }
    size_record.assert_called_once_with(2, attributes)
    latency_record.assert_called_once()
    assert latency_record.call_args.args[0] >= 0
    assert latency_record.call_args.args[1] == attributes
