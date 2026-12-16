# Architecture

## Parts

| Part | Role |
|---|---|
| Freezers | Ten freezers in the store. They measure temperature, install software and carry out maintenance. |
| Store API | The only way to reach the freezers (`docs/store-api.md`). Hosted elsewhere; not ours to change. |
| Store cloud (`storecloud`) | This service. Reads the freezers through the store API, keeps their history, decides maintenance requests, serves an HTTP API and a dashboard. |
| SQLite | Freezers, readings and maintenance decisions. |
| Fake store (`storecloud.fakestore`) | A stand-in for freezers and store API, for development and tests. |

The service only makes outgoing calls to the store API. Nothing calls the service
except its own users, so it can run on a laptop.

## Modules

| Module | Content |
|---|---|
| `config.py` | Settings from the environment. |
| `storeapi.py` | Data shapes of the store API and `StoreApi`, one method per call. |
| `db.py` | Tables and `Database`, the only code that touches SQLAlchemy sessions. |
| `sync.py` | Copies freezer states and new readings from the store API to the database. |
| `maintenance.py` | Decides pending maintenance requests: checks the technician pass and the request. |
| `rollout.py` | `RolloutManager`: starts software rollouts and advances them, in memory (`run_once`). |
| `app.py` | `create_app`, the HTTP API, the dashboard and `Worker`, the background loop. |
| `static/index.html` | The dashboard: one page that reads the HTTP API, including the rollout view. |
| `fakestore/world.py` | `FakeStore`: the ten freezers and their behaviour. |
| `fakestore/app.py` | The store API served from a `FakeStore`; `in_process_api` for tests. |

## Flow

Every `POLL_INTERVAL_SECONDS` the `Worker` does one pass:

1. `sync_freezers`: fetch all freezer states and new readings before opening a
   write transaction. Commit them together so readers see a complete snapshot.
   If a fetch fails, the previous snapshot stays intact.
2. `Approver.run_once`: fetch the pending maintenance requests, decide each one,
   send the decision to the store API and record it.
3. `RolloutManager.run_once`: advance the running software rollout one step: send
   install commands to `pending` freezers and read the install state of the others.
   Rollouts are kept in memory, not in the database
   (see [software rollouts](remote-software-installation.md#state-and-restarts)).

A failed pass is logged and shown as `sync_error` in `GET /summary`; the next pass
tries again.

### Approving maintenance requests

`maintenance.py` approves a request only when every check passes. Anything else is
rejected with a short reason, and the freezer does not carry it out. A request that
causes an unexpected error while it is checked is rejected too; the worker keeps running.

- **Technician pass.** The algorithm, key, issuer and audience come only from
  `GET /technician-pass-key`. The pass cannot choose them, so an unsigned pass
  (`alg: none`) or one signed with another algorithm is refused. The pass must carry
  `exp`, `iat`, `sub`, `iss` and `aud`; `sub` must be a non-empty string, and `aud`
  must be this store's id.
- **Validity period.** `exp`, `iat` and `nbf` (when present) are compared with the
  service clock, with a leeway of 120 seconds. An expired pass, or one not yet valid,
  is rejected.
- **Request.** `action` is `set_setpoint` or `defrost`; `params` holds exactly the one
  parameter of that action. `setpoint_c` is a finite number from -30.0 to -12.0 °C.
  `duration_minutes` is a whole number from 5 to 60. Booleans, strings, NaN and
  infinity are rejected.
- **Logging.** The decision, request id and reason are logged. Passes and tokens are
  not.

A freezer is **offline** when the store API says so or when its `last_seen` is more
than `OFFLINE_AFTER_SECONDS` old. It has an **alarm** when it is warmer than
`ALARM_ABOVE_C`; while it defrosts the limit is `DEFROST_ALARM_ABOVE_C`, because a
defrost warms it a little. Both are computed when the API is asked.

## HTTP API of the service

| Call | Returns |
|---|---|
| `GET /health` | `{"status": "ok"}` |
| `GET /freezers?status=online\|offline` | Freezers with status, temperature, setpoint, door, defrost, software version, alarm |
| `GET /freezers/{id}` | One freezer |
| `GET /freezers/{id}/readings?limit=` | Readings, newest first |
| `GET /summary` | Counts, software versions in use, time and error of the last pass |
| `GET /software` | Installable software, as listed by the store API |
| `POST /rollouts` | Starts a software rollout (`201`; `404`, `422` or `409` when refused) |
| `GET /rollouts` | Rollouts, newest first |
| `GET /rollouts/{id}` | One rollout with the state of each freezer |
| `GET /maintenance-requests?limit=` | Decided maintenance requests, newest first |
| `GET /` | Dashboard |

## The fake store

`FakeStore` follows `docs/store-api.md`. Its state moves with a clock that is passed
in, so unit tests control time. Its freezers are well behaved: they are reachable and
an install command succeeds.

Hooks for tests: `enqueue_request` (a technician asks for maintenance) and
`mint_pass`.

## Design rules

- Only `storeapi.py` knows HTTP details of the store API; only `db.py` opens sessions.
- Logic takes its clock and its `StoreApi` as parameters, so tests need no network
  and no waiting.
- Background work starts in the lifespan of the app and stops with it.
- Keep freezer records, readings and maintenance decisions in the database so
  they survive a service restart.
- [Software rollouts](features/remote-software-installation.md#rollout-state) are
  the exception. Prefer in-memory state shared by the API and background worker
  within one app instance. No rollout tables or restart recovery are required.
- `create_app(settings, store_api=...)` is how the acceptance tests start the
  service; keep that signature.
- Timestamps are stored as Unix seconds in UTC and returned as ISO 8601.

## Limits

One process, no user accounts on the service itself, an unbounded readings table.
