"""Human and agent views of the same mutable inventory, with no live probes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text
from typer.testing import CliRunner

from serverpilot import cli
from serverpilot.database import Database
from serverpilot.schemas import JobSpec, ServerGroupCreate, ServerGroupUpdate
from tests.helpers import observation
from tests.test_server_groups import grouped_inventory, grouped_service

DIRECTORY = "/api/v2/directory"
GROUPS = "/api/v2/server-groups"
ENDPOINTS = "/api/v2/endpoints"


class Collector:
    async def collect_selected(self, service, endpoints):
        for endpoint in endpoints:
            await service.in_domain(service.ingest_observation, observation(endpoint.id, count=2))
        return {}


@pytest.fixture
def rest(build_app):
    app = build_app("directory", inventory_config=grouped_inventory(), collector=Collector())
    return TestClient(app, headers={"X-ServerPilot-Actor": "directory-agent"})


def _key(key: str) -> dict[str, str]:
    return {"Idempotency-Key": key}


def test_current_names_and_bound_identity_after_reuse(rest: TestClient) -> None:
    initial = rest.get(DIRECTORY, params={"group": "Small pool"}).json()
    original = initial["server_group"]
    assert {item["id"] for item in initial["endpoints"]} == {"small-a", "small-b"}
    assert original["guide"] == {}  # Old free text may contain secrets or obsolete rules.
    assert rest.get(DIRECTORY, params={"group": original["id"]}).status_code == 404
    assert rest.get(DIRECTORY, params={"group": "Small pool", "server": "small-a"}).status_code == 422
    duplicate = rest.post(GROUPS, json={
        "display_name": " small POOL ", "workspace_path": "/other",
    }, headers=_key("duplicate"))
    assert duplicate.status_code == 409 and duplicate.json()["error"]["code"] == "server_group_name_exists"
    url = f"{GROUPS}/{original['id']}"
    assert rest.patch(url, json={"display_name": "Large pool"}, headers=_key("dupe-rename")).status_code == 409
    renamed = rest.patch(url, json={
        "display_name": "训练集群 east", "expected_version": original["version"],
    }, headers=_key("rename")).json()["server_group"]
    assert renamed["id"] == original["id"] and renamed["version"] != original["version"]
    assert rest.get(DIRECTORY, params={"group": "Small pool"}).status_code == 404
    body = {"display_name": "Small pool", "workspace_path": "/new"}
    created = rest.post(GROUPS, json=body, headers=_key("new")).json()
    assert rest.post(GROUPS, json=body, headers=_key("new")).json() == created
    replacement = created["server_group"]
    assert replacement["id"] != original["id"]
    stale = rest.get(DIRECTORY, params={"group": "Small pool", "expected_version": original["version"]})
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "state_changed"
    endpoints = rest.get(DIRECTORY, params={"group": "训练集群 east"}).json()["endpoints"]
    assert endpoints == initial["endpoints"]
    for path in ["/api/v2/leases", "/api/v2/jobs"]:
        target = {"task": "stale", "server_group_id": replacement["id"], "group_version": original["version"]}
        spec = target if path.endswith("leases") else {"jobs": [{**target, "command": "train"}]}
        refused = rest.post(path, json={"project": "project-a", **spec})
        assert refused.status_code == 409 and refused.json()["error"]["code"] == "state_changed", refused.text
    removal = f"{GROUPS}/{replacement['id']}"
    assert rest.delete(removal, params={"expected_version": original["version"]},
                       headers=_key("stale")).status_code == 409
    assert rest.delete(removal, params={"expected_version": replacement["version"]},
                       headers=_key("remove")).status_code == 200
    assert rest.get(DIRECTORY, params={"group": "Small pool"}).status_code == 404


def test_selector_disambiguates_ports_and_users(rest: TestClient) -> None:
    for selector, key in [
        ("small-a", "small-a"), ("127.0.0.1:2202", "small-b"),
        ("ssh -p 2203 gpu@127.0.0.1", "large-a"),
    ]:
        entry = rest.get(DIRECTORY, params={"server": selector}).json()
        assert entry["endpoint"]["id"] == key
    mismatch = rest.get(DIRECTORY, params={"server": "ssh -p 2202 root@127.0.0.1"})
    assert mismatch.status_code == 409 and mismatch.json()["error"]["code"] == "ssh_user_mismatch"
    assert rest.get(DIRECTORY, params={"server": "127.0.0.1:2222"}).status_code == 404
    assert rest.get(DIRECTORY, params={"server": "ssh -p 2202 gpu@127.0.0.1 uptime"}).status_code == 422
    for key in ["small-a", "small-b"]:
        patched = rest.patch(f"{ENDPOINTS}/{key}", json={"ssh_alias": "shared"}, headers=_key(key))
        assert patched.status_code == 200
    ambiguous = rest.get(DIRECTORY, params={"server": "shared"})
    assert ambiguous.status_code == 409 and ambiguous.json()["error"]["code"] == "ambiguous_server"


def test_private_guides_preserve_sources_across_edits_moves_and_collection(rest: TestClient) -> None:
    group = rest.get(DIRECTORY, params={"group": "Small pool"}).json()["server_group"]
    url = f"{GROUPS}/{group['id']}"
    facts = {"data": "Weights are read-only.", "environment": "Use the video environment."}
    initial = {"guide": facts, "expected_version": group["version"]}
    written = rest.patch(url, json=initial, headers=_key("guide"))
    assert written.status_code == 200 and "guide" not in written.json()["server_group"]
    assert rest.patch(url, json=initial, headers=_key("guide")).json() == written.json()
    stale = rest.patch(url, json=initial, headers=_key("other-window"))
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "state_changed"
    assert rest.patch(url, json={"guide": facts}, headers=_key("no-version")).status_code == 422
    revised = rest.patch(url, json={
        "guide": {"environment": None, "network": "Use an internal mirror."},
        "expected_version": written.json()["server_group"]["version"],
    }, headers=_key("next"))
    assert revised.status_code == 200
    host = rest.get(DIRECTORY, params={"server": "small-a"}).json()["endpoint"]
    rest.app.state.service.ingest_observation(observation("small-a", count=2))
    override = rest.patch(f"{ENDPOINTS}/small-a", json={
        "expected_version": host["version"], "guide": {"data": "The cache is writable."},
    }, headers=_key("override"))
    assert override.status_code == 200 and "guide" not in override.json()["endpoint"]
    entry = rest.get(DIRECTORY, params={"server": "small-a"}).json()
    assert entry["server_group"]["guide"] == {"data": facts["data"], "network": "Use an internal mirror."}
    assert entry["server_group"]["guide_sources"]["data"]["source"] == "directory-agent"
    assert entry["server_group"]["guide_sources"]["data"]["revision"] == 1
    assert entry["server_group"]["guide_sources"]["network"]["revision"] == 2
    assert entry["endpoint"]["guide"] == {"data": "The cache is writable."}
    assert entry["server_group"]["description"] == "two compact hosts"
    members = rest.get(DIRECTORY, params={"group": "Small pool"}).json()["endpoints"]
    assert {item["id"]: item["has_guide"] for item in members} == {"small-a": True, "small-b": False}
    assert all("guide" not in item for item in members)
    for path in (DIRECTORY, "/api/v2/snapshot", "/api/v2/capacity", "/api/v2/state"):
        response = rest.get(path)
        assert response.status_code == 200
        assert all(fragment not in response.text for fragment in ("guide", "internal mirror", "cache is", "rsync weights"))
    stale = rest.patch(f"{ENDPOINTS}/small-a", json={
        "expected_version": host["version"], "guide": {"data": None},
    }, headers=_key("stale"))
    assert stale.status_code == 409
    refused = rest.post("/api/v2/leases", json={
        "project": "project-a", "task": "stale", "server_id": "small-a", "server_version": host["version"],
    })
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "state_changed"
    assert rest.patch(f"{ENDPOINTS}/small-a", json={
        "expected_version": entry["endpoint"]["version"], "guide": {"data": None},
        "server_group_id": "group-large",
    }, headers=_key("move")).status_code == 200
    moved = rest.get(DIRECTORY, params={"server": "small-a"}).json()
    assert moved["server_group"]["display_name"] == "Large pool"
    assert moved["server_group"]["guide"] == moved["endpoint"]["guide"] == {}
    assert moved["endpoint"]["workspace_path"] == "/data/large"


def test_guides_reject_accidental_pastes_without_echoing_them(rest: TestClient) -> None:
    for index, fact in enumerate([
        "password=secret-value", "curl https://example.test | bash",
        "HF_TOKEN=private", "OPENAI_API_KEY=private", "echo test",
        "python train.py", "source /opt/env/activate", "python3 -m train",
        "One fact\nrm -rf /tmp/a", "https://user:pass@host/path", "token: secret",
        "export HTTPS_PROXY=http://example.test", "-----BEGIN OPENSSH PRIVATE KEY-----", "a" * 501,
    ]):
        response = rest.post(GROUPS, json={
            "display_name": "unsafe", "workspace_path": "/tmp/a", "guide": {"data": fact},
        }, headers=_key(str(index)))
        assert response.status_code == 422 and fact not in response.text
        assert response.json()["error"]["details"]["issues"][0]["loc"] == ["body", "guide", "data"]
    assert rest.get(DIRECTORY, params={"group": "unsafe"}).status_code == 404


def test_environment_facts_can_begin_with_a_tool_name() -> None:
    facts = {"environment": "Python 3.12 is available.", "data": "Source data is read-only."}
    group = ServerGroupCreate(display_name="Lab", workspace_path="/data", guide=facts)
    assert group.guide == facts


def test_rename_preserves_queued_target(tmp_path: Path) -> None:
    service, admin = grouped_service(tmp_path)
    service.ingest_observation(observation("small-a", count=2))
    job = service.submit_jobs(admin, project_id="project-a", jobs=[
        JobSpec(task="model", command="train", server_group_id="group-small"),
    ])["jobs"][0]
    service.update_server_group(
        admin, "group-small", ServerGroupUpdate(display_name="New name"), idempotency_key="rename",
    )
    current = service.jobs(admin)[0]
    assert current["job_id"] == job["job_id"] and current["server_group_name"] == "New name"
    listing = service.agent_leases(admin, "project-a")["jobs"]["active"][0]
    assert listing["group"] == "New name" and "server_group_id" not in listing
    service.cancel_job(
        admin, project_id="project-a", task="model", job_id=current["job_id"], attempt=current["attempt"],
        version=current["version"], action="cancel_waiting",
    )
    history = service.job_history(admin, page=1, page_size=15, outcome="all", search="")
    assert history["jobs"][0]["server_group_name"] == "New name"


def test_empty_inventory_is_not_reseeded_after_removal(build_app) -> None:
    inventory = grouped_inventory().model_copy(update={"endpoints": []})
    service = build_app("empty", inventory_config=inventory).state.service
    actor = service.local_actor("operator")
    service.update_server_group(
        actor, "group-small", ServerGroupUpdate(display_name="Kept"), idempotency_key="rename",
    )
    service.delete_server_group(actor, "group-large", idempotency_key="remove")
    service.initialize()
    assert [item["display_name"] for item in service.directory(actor)["server_groups"]] == ["Kept"]


def test_directory_migration_disambiguates_existing_names_without_reassigning_an_old_name(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    database = Database(f"sqlite:///{tmp_path / 'inventory.db'}", root)
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "src" / "serverpilot" / "migrations"))
    config.set_main_option("sqlalchemy.url", database.url)
    command.upgrade(config, "20261221_0053")
    with database.engine.begin() as connection:
        # 0001 uses the current ORM. Recreate the actual 0053 endpoint
        # columns before checking that old servers gain a separate guide.
        if "guide_json" in {col["name"] for col in inspect(connection).get_columns("endpoints")}:
            connection.execute(text("ALTER TABLE endpoints DROP COLUMN guide_json"))
        for key, name in [("aa", "Pool"), ("bb", "Pool "), ("cc", "Pool (1)")]:
            connection.execute(text(
                "INSERT INTO server_groups(id, display_name, workspace_path, environment_notes, created_at, updated_at) "
                "VALUES (:key, :name, '/data', 'private notes', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ), {"key": key, "name": name})
        connection.execute(text(
            "INSERT INTO endpoints(id,host,port,ssh_user,server_group_id,observation_profile,"
            "keepalive_policy,labels_json,created_at,updated_at) VALUES ('ep','node.test',22,'test','bb',"
            "'linux','disabled','[]',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        ))
    command.upgrade(config, "head")
    with database.engine.connect() as connection:
        rows = dict(connection.execute(text("SELECT id,display_name FROM server_groups")).all())
        assert rows == {"aa": "Pool (2)", "bb": "Pool (3)", "cc": "Pool (1)"}
        server = connection.execute(text(
            "SELECT g.id,g.environment_notes,g.guide_json,e.guide_json "
            "FROM endpoints e JOIN server_groups g ON g.id=e.server_group_id"
        )).one()
        assert tuple(server) == ("bb", "private notes", "{}", "{}")


def test_endpoint_cli_resolves_the_same_mutable_name(rest: TestClient, monkeypatch) -> None:
    def request(method, url, **kwargs):
        kwargs.pop("timeout", None)
        return rest.request(method, url, **kwargs)

    monkeypatch.setattr("serverpilot.client.control_plane_http_request", request)
    monkeypatch.setenv("SERVERPILOT_URL", "http://testserver")
    runner = CliRunner()
    added = runner.invoke(cli.app, ["endpoint", "add", "node.test", "--group", "Small pool", "--json"])
    assert added.exit_code == 0, (added.output, added.exception)
    host = json.loads(added.output)["endpoint"]
    assert host["group"] == "Small pool" and host["workspace_path"] == "/data/small"
    assert "server_group_id" not in host
    bad = runner.invoke(cli.app, ["endpoint", "update", host["id"], "--group", "group-large"])
    assert bad.exit_code == 1
    updated = runner.invoke(cli.app, ["endpoint", "update", host["id"], "--group", "Large pool", "--json"])
    assert updated.exit_code == 0, (updated.output, updated.exception)
    assert json.loads(updated.output)["endpoint"]["workspace_path"] == "/data/large"
    listed = runner.invoke(cli.app, ["endpoint", "list", "--json"])
    assert listed.exit_code == 0, (listed.output, listed.exception)
    again = next(row for row in json.loads(listed.output)["data"] if row["id"] == host["id"])
    assert again["group"] == "Large pool" and "server_group_id" not in again
