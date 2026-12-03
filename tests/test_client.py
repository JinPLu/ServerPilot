from __future__ import annotations

import httpx
import pytest

from serverpilot.client import (
    CONTROL_PLANE_CLAIM_TIMEOUT_SECONDS,
    CONTROL_PLANE_READ_TIMEOUT_SECONDS,
    BrokerClient,
    BrokerClientError,
    control_plane_request_timeout,
)


def test_client_returns_first_gateway_error_without_retry(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    calls = []

    def request(*args, **kwargs):  # type: ignore[no-untyped-def]
        calls.append((args, kwargs))
        return httpx.Response(
            502,
            json={"error": {"code": "gateway_unavailable", "message": "temporarily unavailable"}},
        )

    monkeypatch.setattr("serverpilot.client.httpx.request", request)

    with pytest.raises(
        BrokerClientError,
        match="broker HTTP 502: gateway_unavailable: temporarily unavailable",
    ):
        BrokerClient("http://127.0.0.1:8787").get("/api/v2/snapshot")
    assert len(calls) == 1
    assert all(call[1]["trust_env"] is False for call in calls)


def test_client_patch_sends_endpoint_update_over_rest(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    calls = []

    def request(method, url, **kwargs):  # type: ignore[no-untyped-def]
        calls.append((method, url, kwargs))
        return httpx.Response(200, json={"schema_version": "v1", "endpoint": {"id": "server-a"}})

    monkeypatch.setattr("serverpilot.client.httpx.request", request)
    response = BrokerClient("http://127.0.0.1:8787", actor="endpoint-admin").patch(
        "/api/v2/endpoints/server-a",
        {"ssh_user": "gpu"},
        idempotency_key="endpoint-update-key",
    )

    assert response["endpoint"]["id"] == "server-a"
    assert calls == [
        (
            "PATCH",
            "http://127.0.0.1:8787/api/v2/endpoints/server-a",
            {
                "headers": {
                    "X-ServerPilot-Actor": "endpoint-admin",
                    "Idempotency-Key": "endpoint-update-key",
                },
                "json": {"ssh_user": "gpu"},
                "params": None,
                "timeout": CONTROL_PLANE_READ_TIMEOUT_SECONDS,
                "trust_env": False,
            },
        )
    ]


def _state(revision: int, current: dict | None = None) -> dict:
    return {
        "schema_version": "v1",
        "snapshot_revision": revision,
        "server_time": "2026-08-06T00:00:00Z",
        "data": {"current": current or {"gpus": [], "leases": []}, "history": {}},
    }


def test_endpoints_read_uses_endpoints_route(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    calls = []

    def request(method, url, **kwargs):  # type: ignore[no-untyped-def]
        calls.append((method, url))
        return httpx.Response(
            200,
            json={
                "schema_version": "v1",
                "snapshot_revision": 11,
                "server_time": "2026-08-06T00:00:00Z",
                "data": [{"id": "server-a"}],
            },
        )

    monkeypatch.setattr("serverpilot.client.httpx.request", request)
    client = BrokerClient("http://127.0.0.1:8787")

    assert client.endpoints()["data"] == [{"id": "server-a"}]
    assert calls == [("GET", "http://127.0.0.1:8787/api/v2/endpoints")]


def test_claim_timeout_outlasts_every_budget_the_server_can_spend() -> None:
    """The caller must never give up while the control plane is still working.

    That is the one failure a claim cannot have: the server goes on to commit
    a lease the caller never learns about and therefore never releases. So the
    wait is not predicted from the request, it is bounded by what the server
    itself is allowed to spend.
    """

    from serverpilot.adapters import direct_claim_budget_seconds
    from serverpilot.plugins import MAX_PROFILE_APPLY_SECONDS

    assert CONTROL_PLANE_CLAIM_TIMEOUT_SECONDS > MAX_PROFILE_APPLY_SECONDS
    assert direct_claim_budget_seconds() < CONTROL_PLANE_CLAIM_TIMEOUT_SECONDS

    assert control_plane_request_timeout("/api/v2/snapshot") == CONTROL_PLANE_READ_TIMEOUT_SECONDS
    for gpu_count in (1, 8, 16):
        assert (
            control_plane_request_timeout("/api/v2/leases", {"gpu_count": gpu_count})
            == CONTROL_PLANE_CLAIM_TIMEOUT_SECONDS
        )


def test_registration_timeout_outlasts_the_collection_it_waits_for() -> None:
    """Registering a host observes it once before answering.

    The plain read budget would expire on a delegated cluster while the
    endpoint had already been created, leaving the caller with a timeout and
    no way to learn whether the machine answered.
    """

    from serverpilot.client import CONTROL_PLANE_REGISTER_TIMEOUT_SECONDS
    from serverpilot.plugins import PLUGIN_OBSERVE_TIMEOUT_SECONDS

    assert CONTROL_PLANE_REGISTER_TIMEOUT_SECONDS > PLUGIN_OBSERVE_TIMEOUT_SECONDS
    assert CONTROL_PLANE_REGISTER_TIMEOUT_SECONDS > CONTROL_PLANE_READ_TIMEOUT_SECONDS
    assert (
        control_plane_request_timeout("/api/v2/endpoints")
        == CONTROL_PLANE_REGISTER_TIMEOUT_SECONDS
    )


def test_broker_client_claim_uses_the_claim_timeout(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    calls = []

    def request(method, url, **kwargs):  # type: ignore[no-untyped-def]
        calls.append((method, url, kwargs["timeout"]))
        return httpx.Response(200, json={"schema_version": "v1", "data": {}})

    monkeypatch.setattr("serverpilot.client.httpx.request", request)
    client = BrokerClient("http://127.0.0.1:8787")
    client.get("/api/v2/snapshot")
    client.post(
        "/api/v2/leases",
        {"gpu_count": 8},
        idempotency_key="claim-eight",
    )

    assert calls == [
        ("GET", "http://127.0.0.1:8787/api/v2/snapshot", CONTROL_PLANE_READ_TIMEOUT_SECONDS),
        (
            "POST",
            "http://127.0.0.1:8787/api/v2/leases",
            CONTROL_PLANE_CLAIM_TIMEOUT_SECONDS,
        ),
    ]


def test_both_clients_carry_the_error_details_a_documented_outcome_needs(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """The two clients differ in how they issue a request, not in what they read.

    `details` is where the broker names the choices behind an answer such as
    group_selection_required. It used to be attached on the MCP path and
    dropped on the CLI path, so the same answer arrived actionable through one
    and stripped through the other.
    """

    import asyncio

    from serverpilot import mcp_server

    body = {
        "schema_version": "v1",
        "error": {
            "code": "group_selection_required",
            "message": "pick a group",
            "details": {"server_groups": [{"id": "group-a"}]},
        },
    }

    def request(_method, _url, **_kwargs):  # type: ignore[no-untyped-def]
        return httpx.Response(409, json=body)

    monkeypatch.setattr("serverpilot.client.httpx.request", request)
    with pytest.raises(BrokerClientError) as sync_error:
        BrokerClient("http://127.0.0.1:8787").post("/api/v2/leases", {}, idempotency_key="k")

    class FakeHttp:
        async def request(self, _method: str, _url: str, **_kwargs: object) -> httpx.Response:
            return httpx.Response(409, json=body)

    async def run() -> None:
        broker = mcp_server._AsyncBroker(
            FakeHttp(),  # type: ignore[arg-type]
            url="http://127.0.0.1:8787",
            actor="agent",
        )
        await broker.post("/api/v2/leases", {})

    with pytest.raises(BrokerClientError) as async_error:
        asyncio.run(run())

    assert sync_error.value.details == async_error.value.details
    assert sync_error.value.details == {"server_groups": [{"id": "group-a"}]}
    assert sync_error.value.code == async_error.value.code == "group_selection_required"
    assert str(sync_error.value) == str(async_error.value)
