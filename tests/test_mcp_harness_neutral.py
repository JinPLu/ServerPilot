from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from serverpilot.client import BrokerClient
from serverpilot.database import Database
from serverpilot.schemas import RequestCreate
from tests.helpers import observation


def _request(task_ref: str) -> RequestCreate:
    return RequestCreate.model_validate(
        {
            "project_id": "project-a",
            "task_ref": task_ref,
            "purpose": "harness-neutral test",
            "duration_seconds": 3600,
            "constraints": {"gpu_count": 1, "placement": "pack"},
        }
    )


def _keys(value: object) -> set[str]:
    if isinstance(value, dict):
        return set(value).union(*(map(_keys, value.values())), set())
    if isinstance(value, list):
        return set().union(*(map(_keys, value)), set())
    return set()


def test_client_emits_only_the_actor_header(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SERVERPILOT_ACTOR", raising=False)
    calls: list[dict[str, object]] = []

    def request(_method: str, _url: str, **kwargs: object) -> httpx.Response:
        calls.append(kwargs)
        return httpx.Response(200, json={"schema_version": "v1", "data": {}})

    monkeypatch.setattr("serverpilot.client.httpx.request", request)
    client = BrokerClient.from_env()
    client.get("/api/v2/snapshot")

    assert client.actor == "agent"
    assert calls[0]["headers"] == {"X-ServerPilot-Actor": "agent"}


def test_historical_contact_column_is_inert_and_not_projected(service, admin) -> None:
    actor = service.local_actor("legacy-contact-agent")
    with service.database.engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE actors SET coordination_uri = 'legacy-contact' "
                "WHERE id = 'legacy-contact-agent'"
            )
        )

    assert service.local_actor("legacy-contact-agent") == actor
    with service.database.engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT coordination_uri FROM actors WHERE id = 'legacy-contact-agent'")
            ).scalar_one()
            == "legacy-contact"
        )

    service.ingest_observation(observation(count=1))
    allocated = service.create_request(
        actor,
        _request("shared-task"),
        idempotency_key="legacy-contact-claim",
    )
    assert allocated["lease"] is not None
    assert "coordination_uri" not in _keys(allocated)
    assert "coordination_uri" not in _keys(service.snapshot(admin))


def test_historical_actor_contact_migration_is_additive(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    database = Database(f"sqlite:///{tmp_path / 'migration.sqlite3'}", root)
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "src" / "serverpilot" / "migrations"))
    config.set_main_option("sqlalchemy.url", database.url)
    command.upgrade(config, "20260811_0016")
    with database.engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO actors "
                "(id, display_name, role, enabled, created_at, updated_at) "
                "VALUES ('legacy-agent', 'Legacy', 'allocator', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        )

    command.upgrade(config, "20260812_0017")

    assert "coordination_uri" in {
        column["name"] for column in inspect(database.engine).get_columns("actors")
    }
    with database.engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT coordination_uri FROM actors WHERE id = 'legacy-agent'")
            ).scalar_one()
            is None
        )
