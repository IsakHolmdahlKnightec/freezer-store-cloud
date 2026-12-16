"""Software rollouts: one decision brings a set of freezers to one software version.

A rollout lives in memory, shared by the API and the background worker of one app instance.
`RolloutManager.run_once` is one progress pass: it reads the freezers once through the store
API, sends the install command to every freezer that does not yet show one, and maps what the
freezers report to the rollout's freezer states. A store API error for one freezer leaves that
freezer as it was and does not stop the others; the next pass tries again.
"""
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace

import httpx

from storecloud.storeapi import FreezerState, StoreApi, StoreApiError

log = logging.getLogger(__name__)

# Freezer states of a rollout.
PENDING = "pending"          # not yet asked to install
SENT = "sent"                # the store API accepted the install command
DOWNLOADING = "downloading"
INSTALLING = "installing"
INSTALLED = "installed"

# Rollout states.
RUNNING = "running"
COMPLETED = "completed"

# The store API's install states that mean the freezer is busy with the rollout's version.
# "installed" is not one of them: a finished install of an older version can linger as the
# latest install, so completion is decided by the freezer's software_version alone.
_STORE_STATES = {"downloading": DOWNLOADING, "installing": INSTALLING}


class UnknownVersion(Exception):
    """The version is not in the software the store API lists. HTTP 404."""


class UnknownFreezer(Exception):
    """A freezer id is not in the store. HTTP 422."""


class RolloutRunning(Exception):
    """Another rollout is still running. HTTP 409."""


@dataclass
class FreezerProgress:
    freezer_id: str
    state: str


@dataclass
class Rollout:
    id: int
    version: str
    state: str
    created_at: float            # unix seconds, UTC
    finished_at: float | None
    freezers: list[FreezerProgress]

    def copy(self) -> "Rollout":
        return replace(self, freezers=[replace(f) for f in self.freezers])


class RolloutManager:
    def __init__(self, api: StoreApi, clock: Callable[[], float]):
        self.api, self.clock = api, clock
        self._lock = threading.Lock()          # guards the registry
        self._pass_lock = threading.Lock()     # one progress pass at a time
        self._rollouts: list[Rollout] = []     # oldest first
        self._next_id = 1

    def start(self, version: str, freezer_ids: list[str] | None = None) -> Rollout:
        """Starts a rollout. Without `freezer_ids` it covers every freezer not on `version`."""
        if version not in {software.version for software in self.api.software()}:
            raise UnknownVersion(version)
        freezers = self.api.freezers()
        if freezer_ids is None:
            ids = [f.id for f in freezers if f.software_version != version]
        else:
            known = {f.id for f in freezers}
            unknown = [freezer_id for freezer_id in freezer_ids if freezer_id not in known]
            if unknown:
                raise UnknownFreezer(", ".join(unknown))
            ids = list(dict.fromkeys(freezer_ids))

        with self._lock:
            if any(r.state == RUNNING for r in self._rollouts):
                raise RolloutRunning()
            now = self.clock()
            rollout = Rollout(
                id=self._next_id, version=version, state=RUNNING, created_at=now, finished_at=None,
                freezers=[FreezerProgress(freezer_id, PENDING) for freezer_id in ids],
            )
            self._next_id += 1
            if not ids:
                rollout.state, rollout.finished_at = COMPLETED, now
            self._rollouts.append(rollout)
            return rollout.copy()

    def list(self) -> list[Rollout]:
        """Newest first."""
        with self._lock:
            return [r.copy() for r in reversed(self._rollouts)]

    def get(self, rollout_id: int) -> Rollout | None:
        with self._lock:
            return next((r.copy() for r in self._rollouts if r.id == rollout_id), None)

    def run_once(self) -> None:
        """One progress pass over the running rollout. Safe to call at any time and repeatedly."""
        with self._pass_lock:
            with self._lock:
                running = next((r for r in self._rollouts if r.state == RUNNING), None)
                if running is None:
                    return
                version = running.version
                pending = [(f.freezer_id, f.state) for f in running.freezers if f.state != INSTALLED]
            if not pending:
                return

            try:
                listed = {f.id: f for f in self.api.freezers()}
            except (StoreApiError, httpx.HTTPError) as error:
                log.warning("rollout %s: cannot read freezers: %s", running.id, error)
                return

            # Store API calls happen outside the registry lock; only this pass changes the states.
            new_states = {freezer_id: self._next_state(version, freezer_id, state, listed.get(freezer_id))
                          for freezer_id, state in pending}

            with self._lock:
                for progress in running.freezers:
                    if progress.freezer_id in new_states:
                        progress.state = new_states[progress.freezer_id]
                if all(f.state == INSTALLED for f in running.freezers):
                    running.state, running.finished_at = COMPLETED, self.clock()

    def _next_state(self, version: str, freezer_id: str, state: str, freezer: FreezerState | None) -> str:
        if freezer is None:
            return state  # the store no longer lists it; keep its state until it does
        install = freezer.install
        if install is not None and install.version == version and install.state in _STORE_STATES:
            return _STORE_STATES[install.state]
        if freezer.software_version == version:
            return INSTALLED
        # No install of this version in progress and not on it: (re)send the install command.
        try:
            self.api.install(freezer_id, version)
            return SENT
        except StoreApiError as error:
            if error.code == "already_installed":
                return INSTALLED
            log.info("rollout install of %s on %s refused: %s", version, freezer_id, error)
            return state
        except httpx.HTTPError as error:
            log.warning("rollout install of %s on %s failed: %s", version, freezer_id, error)
            return state
