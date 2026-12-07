"""data-manager calls from the lifecycle store, manager and CLI carry identity."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from ta_bot import cli_strategy
from ta_bot.services.lifecycle_manager import StrategyLifecycleManager
from ta_bot.services.lifecycle_store import DataManagerLifecycleStore
from tests.test_cli_strategy import _FakeOpener, _FakeResponse


@pytest.fixture(autouse=True)
def _identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DM_SERVICE_NAME", "svc-test")
    monkeypatch.delenv("DM_SERVICE_TOKEN", raising=False)


def _store_with_capture() -> tuple[DataManagerLifecycleStore, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"state": "x", "events": [], "event_id": "e"})

    store = DataManagerLifecycleStore("http://dm.local")
    store._client = httpx.AsyncClient(
        headers=store._client.headers, transport=httpx.MockTransport(handler)
    )
    return store, seen


@pytest.mark.asyncio
async def test_store_calls_carry_identity_without_token() -> None:
    store, seen = _store_with_capture()
    await store.get_current_lifecycle_state("s1")
    await store.create_lifecycle_event({"strategy_id": "s1"})
    await store.get_lifecycle_history("s1")
    assert [r.method for r in seen] == ["GET", "POST", "GET"]
    for req in seen:
        assert req.headers["x-petrosa-service"] == "svc-test"
        assert "authorization" not in req.headers


@pytest.mark.asyncio
async def test_store_calls_carry_authorization_with_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DM_SERVICE_TOKEN", "tok-123")
    store, seen = _store_with_capture()
    await store.get_current_lifecycle_state("s1")
    assert seen[0].headers["authorization"] == "Bearer tok-123"


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [None, "tok-123"])
async def test_manager_reconstruct_client_carries_identity(
    monkeypatch: pytest.MonkeyPatch, token: str | None
) -> None:
    if token:
        monkeypatch.setenv("DM_SERVICE_TOKEN", token)
    manager = StrategyLifecycleManager(
        store=MagicMock(), data_manager_url="http://dm.local"
    )
    response = MagicMock(status_code=200)
    response.json.return_value = {"success": False}
    client = AsyncMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.get = AsyncMock(return_value=response)
    with patch("httpx.AsyncClient", return_value=client) as cls:
        await manager._enrich_with_cio_context([{"decision_id": "d1"}])
    headers = cls.call_args.kwargs["headers"]
    assert headers["X-Petrosa-Service"] == "svc-test"
    assert ("Authorization" in headers) == bool(token)


def test_cli_data_manager_calls_carry_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DM_SERVICE_TOKEN", "tok-123")
    fake: Any = _FakeOpener(_FakeResponse(200, json.dumps({}).encode()))
    cli_strategy._post_strategy("http://dm.local/a", {}, 5.0, opener=fake)
    cli_strategy._get_strategy("http://dm.local/a", 5.0, opener=fake)
    for sent in fake.requests:
        headers = {k.lower(): v for k, v in sent["headers"].items()}
        assert headers["x-petrosa-service"] == "svc-test"
        assert headers["authorization"] == "Bearer tok-123"


def test_cli_post_json_adds_no_identity_by_default() -> None:
    fake: Any = _FakeOpener(_FakeResponse(200, b"{}"))
    cli_strategy._post_json("http://cio.local/a", {}, 5.0, opener=fake)
    headers = {k.lower() for k in fake.requests[0]["headers"]}
    assert "x-petrosa-service" not in headers


def _run_cli(monkeypatch: pytest.MonkeyPatch, argv: list[str], body: bytes) -> Any:
    fake: Any = _FakeOpener(_FakeResponse(201, body))
    monkeypatch.setattr(
        cli_strategy.urllib.request, "build_opener", lambda *a, **kw: fake
    )
    assert cli_strategy.main(argv) == 0
    assert len(fake.requests) == 1
    return {k.lower(): v for k, v in fake.requests[0]["headers"].items()}


@pytest.mark.parametrize("token", [None, "tok-123"])
def test_persist_characterization_carries_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, token: str | None
) -> None:
    from tests.test_cli_strategy import _write_artifact

    if token:
        monkeypatch.setenv("DM_SERVICE_TOKEN", token)
    headers = _run_cli(
        monkeypatch,
        [
            "persist-characterization",
            "--artifact-file",
            str(_write_artifact(tmp_path)),
            "--strategy-version",
            "v1",
            "--data-manager-url",
            "http://dm.local",
        ],
        b"{}",
    )
    assert headers["x-petrosa-service"] == "svc-test"
    assert ("authorization" in headers) == bool(token)


def test_register_with_cio_carries_no_data_manager_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DM_SERVICE_TOKEN", "tok-123")
    headers = _run_cli(
        monkeypatch,
        [
            "register-with-cio",
            "--strategy-id",
            "momentum-v3",
            "--position-size-usd",
            "5000",
            "--leverage",
            "3",
            "--cio-url",
            "http://cio.local",
        ],
        b"{}",
    )
    assert "x-petrosa-service" not in headers
    assert "authorization" not in headers
    assert "tok-123" not in " ".join(headers.values())
