# Remote software installation

The service can install software on the freezers of the store for you. You choose a
version and, optionally, the freezers. The service tells each freezer to install it and
follows every install until it is done. One such job is a **rollout**.

The feature is described in [`features/remote-software-installation.md`](features/remote-software-installation.md).
This page explains how to use it, what its states mean and how it behaves when the
service restarts.

## Start a rollout

Open the rollout view on the dashboard (<http://localhost:8000>). It shows the rollouts
and, for one rollout, every freezer with its state. Start a rollout from there, choosing
one of the versions listed by `GET /software`.

By default a rollout covers every freezer that does not run the chosen version yet.
To limit it, pick the freezers first; the service then installs on exactly those, in
the order you gave.

Or call the HTTP API directly:

```bash
curl -X POST http://localhost:8000/rollouts \
  -H 'Content-Type: application/json' \
  -d '{"version": "2.0.0", "freezer_ids": ["frys-01", "frys-02"]}'
```

Leave out `freezer_ids` to cover all freezers that are not on the version yet.

## Rollout and freezer states

A rollout has one state:

| `state` | Meaning |
|---|---|
| `running` | At least one freezer of the rollout is not installed yet. |
| `completed` | Every freezer of the rollout is `installed`. `finished_at` is set. |

Each freezer of the rollout has its own state:

| `state` | Meaning |
|---|---|
| `pending` | Waiting for its turn. The install command has not been sent yet. |
| `sent` | The store API has accepted the install command for the freezer. |
| `downloading` | The freezer fetches the software (the store API reports `downloading`). |
| `installing` | The freezer installs the software and restarts (`installing`). |
| `installed` | Done. The freezer runs the new version (`installed`). |

The `sent`, `downloading`, `installing` and `installed` states follow the install that
the store API reports for the freezer (see the `install` field in `docs/store-api.md`).
`sent` is the service's own state: the install command was accepted, but the store API
has not reported progress yet.

Only one rollout can be `running` at a time. Starting another one while a rollout runs
is refused with `409`.

## HTTP API

| Call | Returns |
|---|---|
| `GET /software` | Installable software, as listed by the store API |
| `POST /rollouts` | Starts a rollout. Body: `{"version": "2.0.0", "freezer_ids": [...]}`; only `version` is required. Answers `201` with the rollout. |
| `GET /rollouts` | All rollouts, newest first |
| `GET /rollouts/{id}` | One rollout, with the state of each freezer |

Errors on `POST /rollouts`:

| Status | When |
|---|---|
| `404` | The version is not installable. |
| `422` | A freezer id is unknown, or the body is invalid. |
| `409` | Another rollout is `running`. |

`GET /rollouts/{id}` answers `404` for an unknown id.

A rollout looks like this:

```json
{
  "id": 1,
  "version": "2.0.0",
  "state": "running",
  "created_at": "2026-11-20T09:16:00Z",
  "finished_at": null,
  "freezers": [
    {"freezer_id": "frys-01", "state": "installed"},
    {"freezer_id": "frys-03", "state": "pending"}
  ]
}
```

Times are ISO 8601 in UTC. `finished_at` is `null` until the rollout is `completed`.

## How a rollout advances

The background worker advances the running rollout once per poll pass (see the **Flow**
section of `architecture.md`), every `POLL_INTERVAL_SECONDS`. A pass sends the install
command to freezers that are `pending` and reads the install state of the others from
the store API. A store API error or an unreachable freezer must not stop the rollout
or block the other freezers; the failing freezer is tried again on a later pass.

A rollout therefore takes as long as the installs on the freezers take, plus up to one
poll interval per step.

## State and restarts

Rollouts are kept **in memory**, in the one running service. There are no rollout tables
in the database.

- The API and the background worker of the same service share the same rollouts, so
  a rollout started over HTTP shows its progress on the next refresh.
- After a service restart the rollout list is **empty**. Interrupted rollouts are not
  resumed, and their history is not restored.
- A restart does **not** undo software that a freezer has already installed. The freezers
  keep running what they have. To bring the rest of the store to the version, start a new
  rollout for the freezers that are not on it yet; the default selection does this.

Freezer records, readings and maintenance decisions are kept in the database and survive
a restart as before.

## Limits

Rollout state exists only in one process. Running more than one instance of the service
gives each instance its own rollouts.
