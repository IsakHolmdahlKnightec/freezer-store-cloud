"""The rollout HTTP API: starting, listing and following rollouts through the app, on the fake
store and a controlled clock."""
import pytest
from fastapi.testclient import TestClient

from storecloud.app import create_app
from storecloud.config import Settings
from storecloud.fakestore.app import in_process_api
from storecloud.fakestore.world import FakeStore, Timings

NEW = "2.0.0"


@pytest.fixture
def store(clock) -> FakeStore:
    return FakeStore(clock=clock, timings=Timings(download=10.0, install=5.0))


@pytest.fixture
def app(store, clock):
    settings = Settings(_env_file=None, database_url="sqlite://")
    return create_app(settings, store_api=in_process_api(store), clock=clock, background=False)


@pytest.fixture
def client(app):
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def worker(app):
    return app.state.worker


def finish(worker, clock, passes: int = 40, step: float = 1.0) -> None:
    for _ in range(passes):
        worker.run_once()
        clock.advance(step)


def test_start_returns_201_with_the_rollout(client, worker):
    worker.run_once()
    response = client.post("/rollouts", json={"version": NEW, "freezer_ids": ["frys-02", "frys-01"]})
    assert response.status_code == 201
    body = response.json()
    assert body["id"] == 1
    assert body["version"] == NEW
    assert body["state"] == "running"
    assert body["finished_at"] is None
    assert body["freezers"] == [{"freezer_id": "frys-02", "state": "pending"},
                                {"freezer_id": "frys-01", "state": "pending"}]


def test_timestamps_are_iso_8601_utc(client, worker):
    worker.run_once()
    body = client.post("/rollouts", json={"version": NEW}).json()
    assert body["created_at"].endswith("Z")
    assert body["created_at"][:4].isdigit() and "T" in body["created_at"]


def test_default_freezers_are_all_not_on_the_version(client, worker, store):
    worker.run_once()
    store.freezers["frys-03"].software_version = NEW
    body = client.post("/rollouts", json={"version": NEW}).json()
    ids = [f["freezer_id"] for f in body["freezers"]]
    assert len(ids) == 9
    assert "frys-03" not in ids


def test_unknown_version_is_404(client, worker):
    worker.run_once()
    assert client.post("/rollouts", json={"version": "9.9.9"}).status_code == 404


def test_unknown_freezer_is_422(client, worker):
    worker.run_once()
    response = client.post("/rollouts", json={"version": NEW, "freezer_ids": ["frys-99"]})
    assert response.status_code == 422


def test_missing_version_is_422(client, worker):
    assert client.post("/rollouts", json={}).status_code == 422


def test_second_rollout_while_one_runs_is_409(client, worker):
    worker.run_once()
    assert client.post("/rollouts", json={"version": NEW}).status_code == 201
    assert client.post("/rollouts", json={"version": NEW}).status_code == 409


def test_get_unknown_rollout_is_404(client):
    assert client.get("/rollouts/999").status_code == 404


def test_list_is_newest_first(client, worker, clock):
    worker.run_once()
    first = client.post("/rollouts", json={"version": NEW, "freezer_ids": ["frys-01"]}).json()
    finish(worker, clock)
    second = client.post("/rollouts", json={"version": NEW, "freezer_ids": ["frys-02"]}).json()
    assert [r["id"] for r in client.get("/rollouts").json()] == [second["id"], first["id"]]


def test_rollout_progresses_to_completed_with_finished_at(client, worker, clock, store):
    worker.run_once()
    started = client.post("/rollouts", json={"version": NEW, "freezer_ids": ["frys-01", "frys-02"]}).json()
    finish(worker, clock)
    body = client.get(f"/rollouts/{started['id']}").json()
    assert body["state"] == "completed"
    assert body["finished_at"].endswith("Z")
    assert [f["state"] for f in body["freezers"]] == ["installed", "installed"]
    assert store.freezers["frys-01"].software_version == NEW
    assert store.freezers["frys-02"].software_version == NEW


def test_a_failing_rollout_pass_does_not_stop_the_freezer_sync(client, worker, clock, store, monkeypatch):
    def broken_pass():
        raise RuntimeError("rollout pass broke")

    monkeypatch.setattr(worker.rollouts, "run_once", broken_pass)
    worker.run_once()
    assert client.get("/freezers").status_code == 200
    assert len(client.get("/freezers").json()) == 10
    assert client.get("/summary").json()["sync_error"] is None
    clock.advance(1)
    worker.run_once()
    assert client.get("/summary").json()["last_sync"] is not None
