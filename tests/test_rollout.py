"""Software rollouts on the fake store and a controlled clock."""
from datetime import UTC, datetime

import httpx
import pytest

from storecloud.fakestore.app import in_process_api
from storecloud.fakestore.world import FakeStore, Timings
from storecloud.rollout import (
    COMPLETED,
    DOWNLOADING,
    INSTALLED,
    INSTALLING,
    PENDING,
    RUNNING,
    SENT,
    RolloutManager,
    RolloutRunning,
    UnknownFreezer,
    UnknownVersion,
)
from storecloud.storeapi import Install, StoreApi, StoreApiError

NEW = "2.0.0"
ALL = [f"frys-{n:02d}" for n in range(1, 11)]


@pytest.fixture
def fast_store(clock) -> FakeStore:
    return FakeStore(clock=clock, timings=Timings(download=10.0, install=5.0))


@pytest.fixture
def api(fast_store) -> StoreApi:
    return in_process_api(fast_store)


@pytest.fixture
def manager(api, clock) -> RolloutManager:
    return RolloutManager(api, clock)


def states(rollout) -> dict[str, str]:
    return {f.freezer_id: f.state for f in rollout.freezers}


def run_until_done(manager, clock, step: float = 1.0, limit: int = 200) -> None:
    for _ in range(limit):
        manager.run_once()
        rollout = manager.list()[0]
        if rollout.state != RUNNING:
            return
        clock.advance(step)
    raise AssertionError("rollout did not finish")


# -- start -------------------------------------------------------------------------------


def test_default_covers_every_freezer_in_store_order(manager, clock):
    rollout = manager.start(NEW)
    assert rollout.id == 1
    assert rollout.version == NEW
    assert rollout.state == RUNNING
    assert rollout.finished_at is None
    assert rollout.created_at == clock()
    assert [f.freezer_id for f in rollout.freezers] == ALL
    assert {f.state for f in rollout.freezers} == {PENDING}


def test_default_leaves_out_freezers_already_on_the_version(manager, clock, fast_store):
    manager.start(NEW, ["frys-01"])
    run_until_done(manager, clock)
    rollout = manager.start(NEW)
    assert "frys-01" not in states(rollout)
    assert len(rollout.freezers) == 9


def test_explicit_ids_keep_the_given_order(manager):
    rollout = manager.start(NEW, ["frys-04", "frys-02"])
    assert [f.freezer_id for f in rollout.freezers] == ["frys-04", "frys-02"]


def test_explicit_ids_are_not_duplicated(manager):
    rollout = manager.start(NEW, ["frys-02", "frys-02"])
    assert [f.freezer_id for f in rollout.freezers] == ["frys-02"]


def test_unknown_version_is_refused(manager):
    with pytest.raises(UnknownVersion):
        manager.start("9.9.9")


def test_unknown_freezer_is_refused(manager):
    with pytest.raises(UnknownFreezer):
        manager.start(NEW, ["frys-01", "frys-99"])


def test_second_rollout_is_refused_while_one_runs(manager):
    manager.start(NEW, ["frys-01"])
    with pytest.raises(RolloutRunning):
        manager.start(NEW, ["frys-02"])


def test_a_new_rollout_may_start_once_the_last_completed(manager, clock):
    manager.start(NEW, ["frys-01"])
    run_until_done(manager, clock)
    second = manager.start(NEW, ["frys-02"])
    assert second.id == 2


def test_list_is_newest_first_and_get_finds_by_id(manager, clock):
    first = manager.start(NEW, ["frys-01"])
    run_until_done(manager, clock)
    second = manager.start(NEW, ["frys-02"])
    assert [r.id for r in manager.list()] == [second.id, first.id]
    assert manager.get(first.id).freezers[0].freezer_id == "frys-01"
    assert manager.get(999) is None


def test_empty_selection_completes_at_once(manager, clock):
    rollout = manager.start(NEW, [])
    assert rollout.state == COMPLETED
    assert rollout.finished_at == clock()


def test_returned_rollouts_are_snapshots(manager):
    rollout = manager.start(NEW, ["frys-01"])
    rollout.freezers[0].state = "installed"
    rollout.state = COMPLETED
    current = manager.get(rollout.id)
    assert current.state == RUNNING
    assert current.freezers[0].state == PENDING
    listed = manager.list()
    listed[0].freezers.clear()
    assert len(manager.get(rollout.id).freezers) == 1


# -- progress ----------------------------------------------------------------------------


def test_first_pass_sends_the_install_command(manager, fast_store):
    manager.start(NEW, ["frys-01", "frys-02"])
    manager.run_once()
    assert states(manager.list()[0]) == {"frys-01": SENT, "frys-02": SENT}
    assert {i.freezer_id for i in fast_store.all_installs()} == {"frys-01", "frys-02"}


def test_states_follow_the_store_install(manager, clock, fast_store):
    manager.start(NEW, ["frys-01"])
    manager.run_once()
    assert states(manager.list()[0])["frys-01"] == SENT
    clock.advance(1)
    manager.run_once()
    assert states(manager.list()[0])["frys-01"] == DOWNLOADING
    clock.advance(10)
    manager.run_once()
    assert states(manager.list()[0])["frys-01"] == INSTALLING
    clock.advance(5)
    manager.run_once()
    assert states(manager.list()[0])["frys-01"] == INSTALLED


def test_rollout_completes_and_stamps_finish_time(manager, clock, fast_store):
    manager.start(NEW)
    run_until_done(manager, clock)
    rollout = manager.list()[0]
    assert rollout.state == COMPLETED
    assert rollout.finished_at is not None
    assert {f.state for f in rollout.freezers} == {INSTALLED}
    assert {f.software_version for f in fast_store.freezer_states()} == {NEW}


def test_each_freezer_gets_one_install_command(manager, clock, fast_store):
    manager.start(NEW)
    run_until_done(manager, clock)
    assert len(fast_store.all_installs()) == 10


def test_pass_after_completion_is_harmless(manager, clock, fast_store):
    manager.start(NEW, ["frys-01"])
    run_until_done(manager, clock)
    finished = manager.list()[0].finished_at
    clock.advance(30)
    manager.run_once()
    rollout = manager.list()[0]
    assert (rollout.state, rollout.finished_at) == (COMPLETED, finished)
    assert len(fast_store.all_installs()) == 1


def test_pass_with_nothing_running_does_nothing(manager, fast_store):
    manager.run_once()
    assert fast_store.all_installs() == []


def test_freezer_already_on_version_is_installed_without_a_command(manager, fast_store):
    fast_store.freezers["frys-03"].software_version = NEW
    manager.start(NEW, ["frys-03"])
    manager.run_once()
    assert states(manager.list()[0]) == {"frys-03": INSTALLED}
    assert fast_store.all_installs() == []


def test_already_installed_refusal_counts_as_installed(manager, api, monkeypatch):
    def refuse(freezer_id, version):
        raise StoreApiError(409, "already_installed", "already")
    monkeypatch.setattr(api, "install", refuse)
    manager.start(NEW, ["frys-01"])
    manager.run_once()
    assert states(manager.list()[0]) == {"frys-01": INSTALLED}


def test_install_in_progress_refusal_keeps_the_state_and_retries(manager, api, monkeypatch, fast_store):
    manager.start(NEW, ["frys-01"])
    original = api.install
    attempts = []

    def busy_once(freezer_id, version):
        attempts.append(freezer_id)
        if len(attempts) == 1:
            raise StoreApiError(409, "install_in_progress", "busy")
        return original(freezer_id, version)
    monkeypatch.setattr(api, "install", busy_once)

    manager.run_once()
    assert states(manager.list()[0]) == {"frys-01": PENDING}
    manager.run_once()
    assert states(manager.list()[0]) == {"frys-01": SENT}


def test_failing_freezer_does_not_block_the_others(manager, api, monkeypatch, clock, fast_store):
    original = api.install

    def broken_for_02(freezer_id, version):
        if freezer_id == "frys-02":
            raise httpx.ConnectError("unreachable")
        return original(freezer_id, version)
    monkeypatch.setattr(api, "install", broken_for_02)

    manager.start(NEW, ["frys-01", "frys-02", "frys-03"])
    manager.run_once()
    assert states(manager.list()[0]) == {"frys-01": SENT, "frys-02": PENDING, "frys-03": SENT}
    for _ in range(30):   # frys-02 is never reached: the rollout keeps running, the others finish
        clock.advance(1)
        manager.run_once()
    rollout = manager.list()[0]
    assert rollout.state == RUNNING
    assert states(rollout) == {"frys-01": INSTALLED, "frys-02": PENDING, "frys-03": INSTALLED}


def test_store_api_error_on_read_leaves_the_rollout_unchanged(manager, api, monkeypatch):
    manager.start(NEW, ["frys-01"])

    def down():
        raise httpx.ConnectError("store unreachable")
    monkeypatch.setattr(api, "freezers", down)
    manager.run_once()
    assert states(manager.list()[0]) == {"frys-01": PENDING}


def test_freezer_missing_from_the_store_keeps_its_state(manager, api, monkeypatch):
    manager.start(NEW, ["frys-01"])
    monkeypatch.setattr(api, "freezers", lambda: [])
    manager.run_once()
    assert states(manager.list()[0]) == {"frys-01": PENDING}


def test_failed_install_is_sent_again(manager, clock, fast_store):
    manager.start(NEW, ["frys-01"])
    manager.run_once()
    fast_store.freezers["frys-01"].install.state = "failed"
    fast_store.freezers["frys-01"].install.error = "disk full"
    manager.run_once()
    assert states(manager.list()[0]) == {"frys-01": SENT}
    run_until_done(manager, clock)
    assert manager.list()[0].state == COMPLETED


def test_stale_installed_record_of_another_version_does_not_complete(manager, fast_store):
    # The freezer's latest install is an older install of NEW; it runs 1.4.2 now.
    fast_store.freezers["frys-01"].install = Install(
        id="old", freezer_id="frys-01", version=NEW, state="installed", progress_pct=100,
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    manager.start(NEW, ["frys-01"])
    manager.run_once()
    assert states(manager.list()[0]) == {"frys-01": SENT}
    assert len(fast_store.all_installs()) == 1
