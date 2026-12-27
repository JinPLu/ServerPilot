"""Exercise registration, observation and host key trust without a real SSH peer."""

from __future__ import annotations

import base64
import subprocess
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from serverpilot import api, host_identity
from serverpilot.collector import SSHCollector
from serverpilot.host_identity import (
    HostKey,
    HostKeyError,
    HostTrust,
    parse_ssh,
    scan_host_key,
    split_address,
)
from serverpilot.schemas import EndpointCreate, EndpointUpdate, JobSpec
from serverpilot.service import BrokerError
from tests.helpers import observation


def key(byte: bytes) -> HostKey:
    raw = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + byte * 32
    return HostKey("ssh-ed25519", base64.b64encode(raw).decode())


def test_ssh_parser_supports_hostname_ipv4_and_ipv6() -> None:
    assert parse_ssh("ssh -p 7212 gpu@Node.Test") == ("node.test", 7212, "gpu")
    assert parse_ssh("ssh root@192.0.2.1") == ("192.0.2.1", 22, "root")
    assert parse_ssh("ssh -p24 gpu@[2001:db8::1]") == ("2001:db8::1", 24, "gpu")
    assert split_address("[2001:db8::1]:7212") == ("2001:db8::1", 7212)
    server = EndpointCreate.model_validate(
        {"ssh": "ssh -p 7212 gpu@192.0.2.1", "workspace_path": "/home"}
    )
    assert server.id == "server-192-0-2-1-p7212"
    with pytest.raises(ValidationError):
        EndpointCreate.model_validate(
            {"ssh": "ssh gpu@a.test", "port": 2222, "workspace_path": "/home"}
        )


@pytest.mark.parametrize(
    "destination",
    [
        "",
        "ssh node.test",
        "ssh user@node.test sh",
        "ssh -i /key user@node.test",
        "ssh -p 7212 -p 8317 user@node.test",
        "ssh -p 0 u@n",
        "ssh -p 65536 u@n",
        "ssh u@node.test;echo",
        "ssh u@-f",
        "ssh u@foo,bar",
        "ssh u@node.test\nssh u@node.test",
        "ssh u@192.0.2.1/24",
        "ssh u@node.test:7212",
        "ssh -o StrictHostKeyChecking=no u@node.test",
    ],
)
def test_invalid_destination_is_not_executed(destination: str) -> None:
    with pytest.raises(ValueError):
        parse_ssh(destination)


def test_sealed_scan_validates_the_public_key_without_a_login(monkeypatch) -> None:
    expected = key(b"a")
    runner = subprocess.run
    output = f"[node.test]:7212 ssh-ed25519 {expected.blob}\n".encode()

    def subprocess_run(args, **kwargs):
        if args[0] == "ssh-keygen":
            return runner(args, **kwargs)
        assert args == [
            "ssh-keyscan",
            "-T",
            "5",
            "-p",
            "7212",
            "-t",
            "ed25519,ecdsa,rsa",
            "node.test",
        ]
        return subprocess.CompletedProcess(args, 0, stdout=output)

    monkeypatch.setattr(subprocess, "run", subprocess_run)
    assert scan_host_key("node.test", 7212) == expected
    output = b"node.test ssh-ed25519 AAAA\n"
    with pytest.raises(HostKeyError):
        scan_host_key("node.test", 7212)


class Lab:
    def __init__(self, home: Path):
        self.path = home / ".ssh" / "known_hosts"
        self.path.parent.mkdir()
        self.key = key(b"a")
        self.calls: list[str] = []
        self.scans: list[tuple[str, int]] = []
        self.failure: str | None = None
        self.scan_error = False

    def scan(self, host: str, port: int) -> HostKey:
        self.scans.append((host, port))
        if self.scan_error:
            raise HostKeyError("host_key_unavailable", "no test key")
        return self.key

    async def collect_selected(self, service, endpoints):
        (endpoint,) = endpoints
        self.calls.append(endpoint.id)
        entry = f"[{endpoint.host}]:{endpoint.port} ssh-ed25519 {self.key.blob}"
        present = self.path.exists() and entry in self.path.read_text().splitlines()
        if self.failure or not present:
            await service.in_domain(
                service.record_provider_failure,
                endpoint.id,
                "test failure",
                self.failure or "host_key_rejected",
            )
        else:
            await service.in_domain(
                service.ingest_observation,
                observation(endpoint.id, count=2, gpu_probe_status="gpu"),
            )
        return {}


def headers(name: str, actor: str = "test-agent") -> dict[str, str]:
    return {"X-ServerPilot-Actor": actor, "Idempotency-Key": name}


@pytest.fixture
def lab(build_app, tmp_path):
    lab = Lab(tmp_path)
    app = build_app("trust", collector=lab)
    app.state.service.host_trust = HostTrust(lab.path, scan=lab.scan)
    client = TestClient(app)
    created = client.post(
        "/api/v2/server-groups",
        json={"display_name": "training", "workspace_path": "/srv/training"},
        headers=headers("group"),
    )
    assert created.status_code == 200, created.text
    return lab, client, created.json()["server_group"]


ROUTE = "/api/v2/endpoints"


def add(client, group, *, uid: str = "new", **changes):
    return client.post(
        ROUTE,
        headers=headers(uid),
        json={
            "ssh": "ssh -p 7212 gpu@Node.Test",
            "server_group_id": group["id"],
            "group_version": group["version"],
            **changes,
        },
    )


def trust_body(reply: dict[str, Any]) -> dict[str, Any]:
    return {
        name: reply["host_key"][name] for name in ("host", "port", "fingerprint", "confirmation")
    }


def test_handoff_between_agent_and_app_preserves_the_host_and_recovers(lab) -> None:
    lab, client, group = lab
    first = add(client, group).json()
    target = first["endpoint"]
    url = f"{ROUTE}/{target['id']}"
    assert first["registered"] and first["changed"]
    assert first["observation"]["verified"] is False
    assert first["observation"]["available_gpu_count"] is None
    assert target["workspace_path"] == "/srv/training" and target["workspace_path_override"] is None
    assert first["host_key"]["fingerprint"] == lab.key.fingerprint
    assert not first["host_key"]["replacing"]
    reviewed = client.get(f"{url}/host-key", headers={"X-ServerPilot-Actor": "app"})
    assert reviewed.headers["cache-control"] == "no-store"
    assert reviewed.json() == {"version": target["version"], "host_key": first["host_key"]}
    assert lab.calls == [target["id"]] and lab.scans == [("node.test", 7212)]
    assert not lab.path.exists()
    repeated = add(client, group, uid="again", id="other-slug").json()
    assert not repeated["changed"] and repeated["endpoint"]["id"] == target["id"]
    assert repeated["host_key"] == first["host_key"]
    assert lab.calls == [target["id"], target["id"]]
    conflicting = add(client, group, uid="conflict", ssh="ssh -p 7212 root@node.test")
    assert conflicting.status_code == 409
    assert conflicting.json()["error"]["details"]["fields"] == ["ssh_user"]
    assert len(lab.calls) == 2
    other = add(client, group, uid="other", ssh="ssh -p 8317 gpu@node.test").json()
    assert other["endpoint"]["id"] != target["id"]
    assert (
        client.post(f"{url}/trust", json=trust_body(other), headers=headers("wrong")).status_code
        == 409
    )
    assert not lab.path.exists()
    result = client.post(
        f"{url}/trust", json=trust_body(first), headers=headers("accept", "app")
    ).json()
    assert result["changed"] and result["observation"]["verified"]
    assert client.get(f"{url}/host-key").json()["host_key"] is None
    assert result["observation"]["available_gpu_count"] == 2
    assert "host_key" not in result
    assert lab.path.read_text() == f"[node.test]:7212 ssh-ed25519 {lab.key.blob}\n"
    replay = client.post(f"{url}/trust", json=trust_body(first), headers=headers("repeat"))
    assert not replay.json()["changed"]
    assert len(lab.path.read_text().splitlines()) == 1
    verified = client.post(f"{url}/verify", headers=headers("verify")).json()
    assert not verified["changed"] and verified["observation"]["verified"]
    lab.failure = "auth_failed"
    failed = client.post(f"{url}/verify", headers=headers("fails")).json()
    assert "host_key" not in failed
    assert failed["observation"]["observed"] and not failed["observation"]["verified"]
    assert failed["observation"]["available_gpu_count"] is None


def test_passive_fingerprint_review_does_not_renew_or_rescan(lab, monkeypatch) -> None:
    lab, client, group = lab
    now = 500
    monkeypatch.setattr(host_identity, "time", SimpleNamespace(monotonic=lambda: now))
    first = add(client, group).json()
    url = f"{ROUTE}/{first['endpoint']['id']}/host-key"
    now += 899
    assert client.get(url).json()["host_key"] == first["host_key"]
    now += 1
    assert client.get(url).json()["host_key"] is None
    assert lab.scans == [("node.test", 7212)]
    assert len(lab.calls) == 1 and not lab.path.exists()


def test_an_unrelated_login_failure_hides_an_earlier_fingerprint(lab) -> None:
    lab, client, group = lab
    first = add(client, group).json()
    url = f"{ROUTE}/{first['endpoint']['id']}"
    lab.failure = "auth_failed"
    assert client.post(f"{url}/verify", headers=headers("retry")).status_code == 200
    assert client.get(f"{url}/host-key").json()["host_key"] is None
    assert lab.scans == [("node.test", 7212)]
    assert not lab.path.exists()


@pytest.mark.parametrize("action", ["verify", "trust"])
def test_failed_rescan_withdraws_old_fingerprint_without_affecting_next_review(lab, action) -> None:
    lab, client, group = lab
    first = add(client, group).json()
    url = f"{ROUTE}/{first['endpoint']['id']}"
    lab.scan_error = True
    body = trust_body(first) if action == "trust" else {}
    result = client.post(f"{url}/{action}", json=body, headers=headers("failed"))
    assert result.status_code == (409 if action == "trust" else 200)
    assert client.get(f"{url}/host-key").json()["host_key"] is None
    lab.scan_error = False
    next_key = client.post(f"{url}/verify", headers=headers("retry")).json()["host_key"]
    assert next_key["confirmation"] != first["host_key"]["confirmation"]
    stale = client.post(f"{url}/trust", json=trust_body(first), headers=headers("late"))
    assert stale.status_code == 409
    assert client.get(f"{url}/host-key").json()["host_key"] == next_key
    assert not lab.path.exists()


def test_key_rotation_requires_a_fresh_decision_and_preserves_other_entries(lab) -> None:
    lab, client, group = lab
    other = f"[node.test]:8317 ssh-ed25519 {key(b'b').blob}\n"
    lab.path.write_text(other + f"[node.test]:7212 ssh-ed25519 {key(b'x').blob}\n")
    old = lab.path.read_bytes()
    first = add(client, group).json()
    assert first["host_key"]["replacing"]
    url = f"{ROUTE}/{first['endpoint']['id']}"
    lab.key = key(b"c")
    changed = client.post(f"{url}/trust", json=trust_body(first), headers=headers("stale"))
    assert changed.json()["error"]["code"] == "host_key_changed"
    assert client.get(f"{url}/host-key").json()["host_key"] is None
    assert lab.path.read_bytes() == old
    renewed = client.post(f"{url}/verify", headers=headers("rescan")).json()
    assert renewed["host_key"]["confirmation"] != first["host_key"]["confirmation"]
    accepted = client.post(f"{url}/trust", json=trust_body(renewed), headers=headers("new"))
    assert accepted.json()["observation"]["verified"]
    assert lab.path.read_text() == other + f"[node.test]:7212 ssh-ed25519 {lab.key.blob}\n"


def test_no_silent_trust_for_shared_entries_or_unavailable_keys(lab) -> None:
    lab, client, group = lab
    lab.path.write_text(f"[node.test]:7212,[other.test]:7212 ssh-ed25519 {key(b'x').blob}\n")
    first = add(client, group).json()
    assert "host_key" not in first and first["host_key_error"]["code"] == "host_key_conflict"
    lab.scan_error = True
    rescan = client.post(
        f"{ROUTE}/{first['endpoint']['id']}/verify", headers=headers("rescan")
    ).json()
    assert rescan["registered"] and rescan["host_key_error"]["code"] == "host_key_unavailable"


def test_updated_or_recreated_server_rejects_stale_mutations(lab) -> None:
    lab, client, group = lab
    first = add(client, group).json()
    url = f"{ROUTE}/{first['endpoint']['id']}"
    version = first["endpoint"]["version"]
    update = {"ssh_user": "operator", "expected_version": version}
    edited = client.patch(url, json=update, headers=headers("edit"))
    assert edited.status_code == 200
    assert client.get(f"{url}/host-key").json()["host_key"] is None
    assert client.patch(url, json=update, headers=headers("race")).status_code == 409
    assert (
        client.delete(
            url, params={"expected_version": version}, headers=headers("stale")
        ).status_code
        == 409
    )
    assert (
        client.post(f"{url}/trust", json=trust_body(first), headers=headers("old-user")).status_code
        == 409
    )
    assert (
        client.delete(
            url,
            params={"expected_version": edited.json()["endpoint"]["version"]},
            headers=headers("delete"),
        ).status_code
        == 200
    )
    second = add(client, group, uid="recreate").json()
    assert second["endpoint"]["version"] != version
    assert (
        client.post(f"{url}/trust", json=trust_body(first), headers=headers("old-row")).status_code
        == 409
    )
    assert not lab.path.exists()


def test_removing_an_accepted_key_cannot_be_undone_by_replaying_the_confirmation(lab) -> None:
    lab, client, group = lab
    first = add(client, group).json()
    url = f"{ROUTE}/{first['endpoint']['id']}/trust"
    assert client.post(url, json=trust_body(first), headers=headers("accept")).status_code == 200
    lab.path.unlink()
    replay = client.post(url, json=trust_body(first), headers=headers("replay"))
    assert replay.json()["error"]["code"] == "host_key_changed"
    assert not lab.path.exists()


def test_hashed_entry_remains_hashed_after_explicit_replacement(tmp_path) -> None:
    path = tmp_path / "known_hosts"
    path.write_text(f"node.test ssh-ed25519 {key(b'a').blob}\n")
    subprocess.run(["ssh-keygen", "-H", "-f", str(path)], capture_output=True, check=True)
    before = path.read_text().split()[0]
    assert before.startswith("|1|")
    endpoint = {
        "id": "test",
        "host": "node.test",
        "port": 22,
        "ssh_user": "gpu",
        "created_at": "test",
    }
    trust = HostTrust(path)
    fresh = key(b"b")
    offer = trust.offer(endpoint, fresh)
    assert offer["replacing"]
    assert trust.accept(endpoint, offer["confirmation"], fresh)
    assert path.read_text() == f"{before} ssh-ed25519 {fresh.blob}\n"


def test_queued_command_cannot_be_redirected_or_orphaned_by_server_edits(service, admin) -> None:
    service.ingest_observation(observation())
    service.submit_jobs(
        admin,
        project_id="project-a",
        jobs=[
            JobSpec(task="queued", command="echo example", server_id="endpoint-a"),
        ],
    )
    with pytest.raises(BrokerError) as move:
        service.update_endpoint(
            admin, "endpoint-a", EndpointUpdate(ssh_user="other"), idempotency_key="edit"
        )
    assert move.value.code == "endpoint_has_active_jobs"
    with pytest.raises(BrokerError) as remove:
        service.delete_endpoint(admin, "endpoint-a", idempotency_key="remove")
    assert remove.value.code == "endpoint_has_active_jobs"


def test_replaying_an_old_registration_never_observes_its_replacement(lab) -> None:
    lab, client, group = lab
    target = add(client, group).json()["endpoint"]["id"]
    assert client.delete(f"{ROUTE}/{target}", headers=headers("delete")).status_code == 200
    assert (
        add(client, group, uid="other", id=target, ssh="ssh -p 8822 gpu@other.test").status_code
        == 200
    )
    assert add(client, group).json()["error"]["code"] == "state_changed"
    assert len(lab.calls) == 2


def test_key_already_on_file_requires_diagnosis_not_reconfirmation(lab) -> None:
    lab, client, group = lab
    lab.path.write_text(f"[node.test]:7212 ssh-ed25519 {lab.key.blob}\n")
    lab.failure = "host_key_rejected"
    first = add(client, group).json()
    assert "host_key" not in first and first["host_key_error"]["code"] == "host_key_conflict"


def test_changed_login_invalidates_capacity_and_discards_old_probe_outcomes(
    service, admin, inventory
) -> None:
    import asyncio

    old = service.collector_endpoint("endpoint-a")
    service.ingest_observation(observation(count=2, gpu_probe_status="gpu"))
    service.update_endpoint(
        admin, old.id, EndpointUpdate(ssh_user="other"), idempotency_key="change"
    )
    current = service.collector_endpoint(old.id)
    assert current._record_version != old._record_version
    assert "_record_version" not in current.model_dump()
    assert not service.endpoint_reachability(old.id)["observed"]
    assert not any(g["publicly_available"] for g in service.snapshot(admin)["data"]["gpus"])

    async def observe(target):
        return observation(target.id, count=2, gpu_probe_status="gpu")

    async def fail(_target):
        raise TimeoutError("delayed failure from previous account")

    collector = SSHCollector(inventory)
    collector.observe_endpoint = observe
    delayed = asyncio.run(collector.observe_and_ingest(service, old))
    assert delayed["ignored"] and not service.endpoint_reachability(old.id)["observed"]
    asyncio.run(collector.observe_and_ingest(service, current))
    assert all(g["publicly_available"] for g in service.snapshot(admin)["data"]["gpus"])
    collector.observe_endpoint = fail
    asyncio.run(collector.observe_and_ingest(service, old))
    assert service.endpoint_reachability(old.id)["error_code"] is None
    service.delete_endpoint(admin, old.id, idempotency_key="remove")
    service.create_endpoint(
        admin,
        EndpointCreate(
            id=old.id, host="replacement.test", port=7212, ssh_user="other", workspace_path="/work"
        ),
        idempotency_key="replace",
    )
    collector.observe_endpoint = observe
    assert asyncio.run(collector.observe_and_ingest(service, current))["ignored"]
    assert not service.endpoint_reachability(old.id)["observed"]


def test_supervisor_picks_up_login_change_without_a_daemon_restart(
    build_app,
    inventory,
    tmp_path,
    monkeypatch,
) -> None:
    inventory.collector.enabled = True
    inventory.endpoints = inventory.endpoints[:1]
    collector = SSHCollector(inventory, control_dir=tmp_path / "sockets")
    observed = {"gpu": Event(), "other": Event()}

    async def observe(target):
        observed[target.ssh_user].set()
        raise TimeoutError("fake probe; no login")

    collector.observe_endpoint = observe
    monkeypatch.setattr(api, "COLLECTOR_SUPERVISOR_INTERVAL_SECONDS", 0.05)
    app = build_app("supervisor", inventory_config=inventory, collector=collector)
    monkeypatch.setattr(app.state.service, "collector_interval_seconds", lambda: 0.05)
    with TestClient(app) as client:
        assert observed["gpu"].wait(timeout=5)
        edited = client.patch(
            f"{ROUTE}/endpoint-a", json={"ssh_user": "other"}, headers=headers("edit")
        )
        assert edited.status_code == 200
        assert observed["other"].wait(timeout=5)
