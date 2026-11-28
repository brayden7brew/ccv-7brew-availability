# Published supervisor shift alerts

This opt-in monitor runs in a separate thread inside the existing `python -m app.mailer` Render worker. It uses the existing database, WIW service-token renewal and mail provider. No additional Render service is required. The monitor only issues GET requests to WIW; it does not modify shifts, availability, time off, or portal permissions.

## Scope

- Published shifts assigned to WIW supervisors (role 5), managers (2), administrators (1), or Jason DeSchon, across all locations visible to the service account. Jason is resolved by an exact, unique roster name; missing/ambiguous identity stops the check for review.
- Changes by **any actor**, including edits, reassignment, unpublishing, deletion, and drop/swap request creation. The initiating employee need not own the shift.
- Email recipients are exclusively `brayden@rva7brew.com` and `brenda@rva7brew.com`. Jason is a monitored employee, **never an alert recipient**. These operational alerts are separate from employee availability notification preferences.
- Initial creation/publication and employee acknowledgments are excluded. The first successful scan establishes a baseline without sending historical alerts.
- Schedule: midnight, 6 AM, noon and 6 PM, America/New_York, including DST. Checks run within about 30 seconds of a boundary when the worker is available. Startup performs the current due check; an outage triggers one catch-up comparison rather than four duplicate runs. A failed read retries after 15 minutes without advancing the snapshot.
- Email includes shift ID, assignee, before/after dates and hours, stand ID, changed fields, and actor/time where WIW supplies history. Several changes to the same shift in a check are grouped. A drop/swap request may produce its own alert as well as a later completed shift-change alert.

## Enable after deployment approval

The code defaults to disabled. Deploy the migration before enabling the worker. Do not use the stale local test-account `.env` to validate production.

1. Deploy the reviewed code and run the normal `alembic upgrade head` deployment migration.
2. In the production Render shell, run `python -m app.shift_watch --preview`. This reads WIW and reports counts, baseline status and the two recipient addresses; it writes no state and sends no emails. Confirm the service account can see every stand and the intended roster.
3. Set `SHIFT_WATCH_ENABLED=true` on the existing email worker, leaving `SHIFT_WATCH_SEND_ENABLED=false`. The next check saves its baseline; subsequent checks queue alerts without sending.
4. Inspect `python -m app.shift_watch --status`, and validate a controlled published-shift edit and a drop/swap request against WIW history. Confirm no employee/Jason recipient is present in `shift_watch_alerts`.
5. After review, set `SHIFT_WATCH_SEND_ENABLED=true` on the worker. `EMAIL_ENABLED=true` is also required. Existing queued alerts will then send to the two fixed recipients.

`--once` runs a due check but does not send emails. It respects the enabled flag and saved six-hour slot. `--status` reports the last successful check, sanitized error code, history gaps and delivery counts without WIW calls. Setting `SHIFT_WATCH_ENABLED=false` stops checks and sending; setting only `SHIFT_WATCH_SEND_ENABLED=false` pauses delivery while still collecting alerts.

## Durability and delivery

One database row per WIW account is locked during a check. Snapshot advancement and unique per-event/per-recipient outbox inserts commit together. Failed reads retain the old cursor. PostgreSQL row locks prevent overlapping worker deployments from processing the same account concurrently.

Messages are durably marked `sending` before the external mail call. A confirmed send becomes `sent`; an exception becomes `needs_review`. An interrupted process can leave `sending`. Neither is automatically resent because the provider may have already accepted it. An administrator should verify provider delivery before manually requeuing a reviewed message. This avoids blind duplicate delivery but is not a guarantee of exactly-once email.

## Coverage limits and operational review

This is polling, not instant notification. A change can wait up to six hours normally, longer during an API/worker outage. The scan covers shifts starting in the past 89 days through the next 365 days; `SHIFT_WATCH_FUTURE_DAYS` can raise the future horizon to 730. This bounds API usage on the shared worker. It does not promise coverage of schedules outside that horizon.

WIW documents a rolling 90-day history period based on shift start time and no retained history for deleted OpenShifts. Known published shifts can still trigger deletion alerts from the saved snapshot plus a returned deleted ID even when history is unavailable. A shift created and deleted between checks may be impossible to classify if WIW has discarded its history. Missing histories are logged and shown by `--status`; monitoring must not be represented as a complete forensic audit.

The monitor uses `updated_at` to identify changed shifts, then consults history to catch changes that were reverted before the check. If WIW does not update that timestamp or omits/delays historical events, those changes may be missed. Current roster roles determine supervisor eligibility; historical role changes are not reconstructed. Ambiguous history assignee names fail the scan rather than guessing. Shifts absent from a complete list without a deleted ID also fail the scan rather than assuming deletion. Changes occurring during a scan defer that scan for a later retry to avoid advancing past an unseen change.

These API assumptions need a production read-only preview and controlled-event validation before enabling email. Unit tests use the documented payload contract, not a live WIW account. Check status/logs regularly; `needs_review`, `sending`, persistent errors and missing history require attention.

Contract reference: [official WIW OpenAPI](https://apidocs.wheniwork.com/external/monolith/docs-master.json), reviewed November 27, 2026. Endpoints: `/2/users`, `/2/shifts`, `/2/shifts/{id}/history`, `/2/swaps`. Swaps are paginated across all statuses so a request completed or canceled between checks can still be observed. Shift lists are read in seven-day chunks; capped or incomplete responses fail without advancing state.
