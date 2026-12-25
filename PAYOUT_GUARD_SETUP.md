# Payout guard: setup and recovery

Plain-language notes for whoever runs the server. Nothing here is needed for the public demo: without the settings below, the site keeps working with fake (mock) payouts only.

## What the guard does

- Real payouts only happen when the request carries the admin token **and** the server is in LIVE mode with the chain settings filled in **and** the storage rule below is met. Everything else gets a fake transaction (the all-`e` hash).
- Real payouts only cover events the server found itself in its own feeds. The admin calls `/analyze` with the full event body from `/live/ingest` (an id alone is rejected with 422); only the `id` is used to find the server's own copy, and the description, place and other fields in the request are ignored. An unknown id gets a 404.
- An event is identified by its feed plus the feed's own event id (for example `usgs:eq-1`). Rewording or nudging the coordinates does not make it a new event.
- Events that have no feed id, or that look like one already paid or in progress (same kind of disaster, within 100 km, within 72 hours by default), are put on hold. NWS global alerts carry no feed id, so they are always held. The near-match check also runs inside the database step that reserves the payout, so two processes cannot both pay near-duplicates. A held event pays nothing until an admin confirms it.
- The money limit is checked inside the database in one step, so even two server processes cannot spend the same vault twice. Mock payouts never count against the real vault.
- A payout is only counted as "not paid" when that is certain (it never left the server, or the chain says it failed). Anything unclear stays **pending**, counts as spent, and blocks all other real payouts until a person checks the chain.

## Settings (environment variables or `.env`)

| Variable | Needed for | Notes |
| --- | --- | --- |
| `SENTINEL_ADMIN_TOKEN` | all admin routes and real payouts | Pick a long random string. Surrounding spaces are ignored. Unset means admin routes answer 503 and real payouts are impossible. |
| `SENTINEL_LEDGER_PERSISTENT` | real payouts | Set to `true` only when the database file lives on storage that survives restarts and redeploys. Without it, real payouts are refused. This is your promise: the server cannot check it. Blank or unset means false; spaces and capitals (` True `) are fine. |
| `SENTINEL_NEAR_MATCH_KM` | optional | Distance for the near-duplicate hold. Default `100`. |
| `SENTINEL_NEAR_MATCH_HOURS` | optional | How long after a payout a nearby event of the same kind is still held. Default `72`. Blank means the default. |
| `SENTINEL_DB_PATH` | optional | Where the SQLite file lives (default `sentinel.db` in the working directory). Point it at your persistent disk, for example `/var/data/sentinel.db`. |
| `SENTINEL_MODE` | real payouts | Must be `LIVE`. In `MOCK` mode nothing real is ever sent, even with the token. |
| `SENTINEL_PRIVATE_KEY`, `RPC_URL`, `CONTRACT_ADDRESS`, `CHAIN_ID` | real payouts | As before. |

### Why the storage flag exists

Render's free plan wipes its disk on every redeploy or restart. The payout record (what was paid, what is pending) lives in that file. If it is wiped, the server forgets it already paid an event and the vault looks full again. So real payouts stay off until you mark the storage as persistent. On Render that means a paid plan with a persistent disk mounted somewhere, `SENTINEL_DB_PATH` pointing into it, and `SENTINEL_LEDGER_PERSISTENT=true`. The flag is not checked against the disk, so setting it on a disk that is not persistent defeats the protection. Only set it when it is true.

After a redeploy on persistent storage nothing changes: the record is still there, pending payouts stay pending, held events stay held. After a redeploy on non-persistent storage the record is gone; keep real payouts off.

## Calls you use as admin

Send the token in the header `X-Admin-Token`.

| What | Call |
| --- | --- |
| Pay a real event | `POST /analyze` with the full event body from `/live/ingest` (only `id` is used; the body must still be complete) |
| See payouts needing a decision | `GET /payouts/pending` |
| See held events | `GET /payouts/held` |
| Confirm a held event | `POST /payouts/held/confirm` with `{"event_key": "<key from the list>"}` |
| Close a pending payout | `POST /payouts/resolve` (see below) |

Confirming a held event sends nothing by itself. After confirming, run the event again (`POST /analyze` or `/simulate` with the token) and it pays once.

## When something is pending

A pending payout means the server cannot tell whether the money moved: the request timed out, no receipt arrived within two minutes, the process died mid-send, or the final database write failed. While one is pending, real payouts for every event are paused.

1. `GET /payouts/pending`. Each entry shows the event id, the amount, the recipient, and the transaction hash if one was recorded.
2. Look the transaction up on the chain explorer (or check the vault contract's recent payouts if there is no hash).
3. If the money moved: `POST /payouts/resolve` with `{"event_id": "...", "outcome": "sent", "tx_hash": "0x..."}`. The hash is required. This records the spend in the ledger and on the dashboard.
4. If it did not move: `POST /payouts/resolve` with `{"event_id": "...", "outcome": "not_sent"}`. The event may then be paid again by running it again. If the payout has a recorded transaction hash, the server first asks the chain (it waits up to 15 seconds) and only accepts `not_sent` when that transaction was mined and reverted. If it is still unknown, or it succeeded, the request is refused (resolve it as `sent` with that hash in the second case). A transaction that was dropped and never mined therefore cannot be closed as not sent through the API; that stays a database edit by someone who has checked the chain.

A transaction hash can sit on only one payout; a hash already recorded elsewhere is refused (the database enforces it too). A payout already marked sent can never be changed or reopened through these routes. If you give a hash different from the one the server recorded at broadcast, the request is refused.

A transaction that was mined and reverted is recorded as failed automatically. Failing before broadcast is also recorded as failed. Both leave the event payable again.

## Limits to know about

- The dashboard's `vault_balance` (from `/status`) does not include pending payouts, but the check that gates real payouts does, so the two can differ until a pending payout is resolved.
- Events are compared by kind across feeds: GDACS codes (`eq`, `tc`, `wf`, `vo`, `dr`) group with the matching EONET and NWS names, and a tsunami counts with earthquakes. This is only used for the hold; it never decides what can be paid.

- The one-at-a-time rule across processes uses the database, so a second process asking for a payout while the first is mid-send is refused and has to be retried.
- The database-level check relies on SQLite. Moving to another database means rechecking that insert.
- Events that were paid before the ledger existed count against the vault (by the amounts stored on their event rows) but are not part of the near-duplicate check.
- A payout is final once the receipt says success. A later chain reorganisation is not handled.

Databases created by the earlier, unreleased 9797d31 build need no migration.
