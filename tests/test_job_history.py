from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import event, inspect, select

from serverpilot import models
from serverpilot.models import Job
from serverpilot.service import ActorContext, BrokerService

HISTORY = "/api/v2/jobs/history"
NOW = datetime(2026, 12, 21, 6, tzinfo=UTC)


def _job(
    number: int,
    state: str = "succeeded",
    *,
    ended_at: datetime | None = NOW,
    task: str | None = None,
    project: str = "project-a",
    actor: str = "agent",
) -> Job:
    return Job(
        id=f"job-{number}", sequence=number, batch_id="batch", actor_id=actor,
        project_id=project, task_ref=task or f"task-{number}", state=state,
        command=f"python train.py --run {number}", gpu_min=1, gpu_max=2, gpu_count=2,
        submitted_at=(ended_at or NOW) - timedelta(minutes=10), ended_at=ended_at,
        attempts=1 if ended_at else 0, endpoint_id="endpoint-a", log_path=f"logs/{number}.log",
    )


def _insert(service: BrokerService, *jobs: Job) -> None:
    service.local_actor("agent")
    with service.database.session() as session:
        session.add_all(jobs)
        session.commit()


@pytest.fixture
def history_app(build_app, monkeypatch):
    app = build_app("history")
    monkeypatch.setattr("serverpilot.service.utcnow", lambda: NOW)
    return app


def test_live_state_and_history_materialize_only_the_requested_jobs(history_app, monkeypatch) -> None:
    service = history_app.state.service
    client = TestClient(history_app)
    ended = [_job(i) for i in range(1, 32)]
    for job in ended[1:]:
        job.after_json = '["job-1"]'
    _insert(service, *ended, _job(32, "running", ended_at=None))

    loaded = []

    @event.listens_for(service.database.Session, "loaded_as_persistent")
    def track_jobs(_session, row) -> None:
        if isinstance(row, Job):
            loaded.append(row.id)

    assert client.get("/api/v2/endpoints").status_code == 200
    service.list_gpus(service.local_actor("agent"))
    assert not loaded

    current = client.get("/api/v2/state?include_history=false").json()["data"]["current"]
    assert [row["job_id"] for row in current["jobs"]] == ["job-32"]
    assert loaded == ["job-32"]
    loaded.clear()

    with monkeypatch.context() as patch:
        def no_queue_projection(*args, **kwargs):
            pytest.fail("history must not resolve dependencies or estimate queue times")

        patch.setattr(service, "_job_views", no_queue_projection)
        page = client.get(HISTORY).json()
    assert page["total"] == 31 and page["page_size"] == 15 and page["page"] == 1
    assert loaded == [f"job-{i}" for i in range(31, 16, -1)]
    assert [row["job_id"] for row in page["jobs"]] == loaded
    first = page["jobs"][0]
    assert first["command"] == "python train.py --run 31"
    assert first["log_path"] == "logs/31.log"
    assert first["gpu_count"] == 2 and first["server_id"] == "endpoint-a"
    assert first["attempt"] == 1 and first["ended_at"] == NOW.isoformat()

    # Clients predating the split still receive the full queue and its details.
    legacy = client.get("/api/v2/state").json()["data"]["current"]["jobs"]
    assert len(legacy) == 32
    assert legacy[1]["after"] == ["task-1"]
    assert client.get("/api/v2/jobs").json()["jobs"] == legacy


def test_history_window_sorting_counts_and_clamped_pages(history_app) -> None:
    client = TestClient(history_app)
    boundary = NOW - timedelta(hours=24)
    _insert(
        history_app.state.service,
        _job(1), _job(2, "failed"), _job(3, "lost"), _job(4, "cancelled"),
        _job(5, "skipped", ended_at=boundary),
        _job(6, ended_at=boundary - timedelta(microseconds=1)),
        _job(7, "queued", ended_at=None),
    )
    counts = {"all": 5, "succeeded": 1, "failed": 2, "other": 2}
    for outcome, ids in {
        "all": [4, 3, 2, 1, 5], "succeeded": [1], "failed": [3, 2], "other": [4, 5],
    }.items():
        data = client.get(HISTORY, params={"filter": outcome}).json()
        assert data["counts"] == counts and data["total"] == len(ids)
        assert [row["job_id"] for row in data["jobs"]] == [f"job-{i}" for i in ids]

    second = client.get(HISTORY, params={"page": 2, "page_size": 2}).json()
    assert [row["job_id"] for row in second["jobs"]] == ["job-2", "job-1"]
    last = client.get(HISTORY, params={"page": 999, "page_size": 2}).json()
    assert last["page"] == 3 and [row["job_id"] for row in last["jobs"]] == ["job-5"]


def test_history_search_is_literal_and_combines_with_outcome(history_app) -> None:
    client = TestClient(history_app)
    _insert(
        history_app.state.service,
        _job(1, "failed", task="训练－Café%_V1"),
        _job(2, "lost", task="训练-cafeAAv1", project="project-b"),
        _job(3, task="训练-cafe%_v1"),
    )
    for term, ids in {
        " 训练-ＣＡＦＥ ": [2, 1], "%_v1": [1], "PROJECT-B": [2], "train.py": [],
    }.items():
        data = client.get(HISTORY, params={"search": term, "filter": "failed"}).json()
        assert data["counts"] == {"all": 3, "succeeded": 1, "failed": 2, "other": 0}
        assert data["total"] == len(ids) and data["page"] == 1
        assert [row["job_id"] for row in data["jobs"]] == [f"job-{i}" for i in ids]


def test_empty_history_and_bad_query_parameters(history_app) -> None:
    client = TestClient(history_app)
    assert client.get(HISTORY, params={"page": 20}).json() == {
        "jobs": [], "counts": {"all": 0, "succeeded": 0, "failed": 0, "other": 0},
        "page": 1, "page_size": 15, "total": 0,
    }
    for params in ({"filter": "lost"}, {"page": 0}, {"page_size": 0}, {"page_size": 101}):
        assert client.get(HISTORY, params=params).status_code == 422


def test_history_counts_and_rows_respect_state_visibility(history_app) -> None:
    service = history_app.state.service
    service.local_actor("another")
    _insert(
        service, _job(1, actor="another"), _job(2, project="project-b"),
        _job(3, "failed", actor="another", project="project-b"),
    )
    actor = ActorContext(id="agent", role="allocator", project_ids=frozenset({"project-a"}))
    visible = service.control_plane_state(actor)["data"]["current"]["jobs"]
    assert {row["job_id"] for row in visible} == {"job-1", "job-2"}
    data = service.job_history(actor, page=1, page_size=15, outcome="all", search="task")
    assert data["counts"]["all"] == data["total"] == 2
    assert data["counts"]["failed"] == 0
    assert [row["job_id"] for row in data["jobs"]] == ["job-2", "job-1"]


def test_history_does_not_mix_results_committed_between_count_and_page(history_app) -> None:
    service = history_app.state.service
    _insert(service, _job(1))
    actor = service.local_actor("agent")
    reads = 0

    @event.listens_for(service.database.Session, "do_orm_execute")
    def finish_job(statement) -> None:
        nonlocal reads
        if statement.is_select:
            reads += 1
            if reads == 2:
                with service.database.session() as writer:
                    writer.add(_job(2))
                    writer.commit()

    first = service.job_history(actor, page=1, page_size=15, outcome="all", search="")
    assert first["total"] == 1 and [job["job_id"] for job in first["jobs"]] == ["job-1"]
    next_read = service.job_history(actor, page=1, page_size=15, outcome="all", search="")
    assert next_read["total"] == 2 and len(next_read["jobs"]) == 2


def test_job_history_index_upgrade_and_downgrade_preserve_jobs(service) -> None:
    _insert(service, _job(1), _job(2, "running", ended_at=None))
    config = Config()
    config.set_main_option("script_location", str(Path(models.__file__).parent / "migrations"))
    config.set_main_option("sqlalchemy.url", service.database.url)

    def check_index(expected: bool) -> None:
        indexes = {index["name"] for index in inspect(service.database.engine).get_indexes("jobs")}
        assert ("ix_job_ended_sequence_state" in indexes) == expected
        with service.database.session() as session:
            assert session.execute(select(Job.id, Job.state).order_by(Job.sequence)).all() == [
                ("job-1", "succeeded"), ("job-2", "running")
            ]

    command.downgrade(config, "20261220_0051")
    check_index(False)
    command.upgrade(config, "20261221_0052")
    check_index(True)
    command.downgrade(config, "20261220_0051")
    check_index(False)
