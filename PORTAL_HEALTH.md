# Portal health monitoring

The existing `python -m app.mailer` worker runs this monitor in an isolated thread
when `PORTAL_HEALTH_ENABLED=true`. No extra Render service is required. Apply
Alembic migrations before enabling it. The first scan runs on startup; subsequent
scans run eight hours after the previous scan. The database preserves the due time
across deployments and a row lock prevents simultaneous scans on multiple workers.
Set the flag to false and restart to disable it.

## Scope

Checks portal `/healthz`, failed/conflicted availability and time-off requests,
approval/deletion queues without progress for an hour, failed/overdue employee
sync batches, notification delivery failures, and enabled supervisor shift
monitoring. Both scans exclude archived employees and time-off approval failures
whose latest failure confirms a full blackout. Unconfirmed writes and technical
failures still trigger alerts. It does not read arbitrary
Render logs, GitHub CI, or audit every live WIW record.

Only automatic repair: requeue a notification marked `missing_address` with zero
send attempts when the active recipient now has a valid address and notification
permission. The regular email worker rechecks access before sending. Previously
attempted emails, uncertain sends, and uncertain WIW writes are never replayed by
this monitor. It does not change approved hours, request decisions, dates,
permissions, quotas, or code deployments.

New issues and completed safe repairs are emailed to brayden@rva7brew.com through
the configured portal mail provider. Unchanged successfully reported issues are
suppressed; resolved issues can alert again if they recur. Email bodies contain
request identifiers, employee/stand names and portal links, not employee reasons,
credentials, or raw provider responses. Successful sending means the provider
accepted the message; it does not prove inbox delivery.

`portal_health_runs` records issues, repairs and delivery status. `sent` means the
provider accepted the alert. `sending` after a crash or `needs_review` after an
error requires inspection; the old message is never blindly resent. A later scan
may send a new report mentioning the delivery problem. `portal_health_state`
records the next scan and issue signatures already reported. Inspect these tables
read-only to verify deployment. `python -m app.portal_health` runs a due check;
it respects both the enable flag and persisted schedule.

## Deployment

1. Push approved code and wait for the web pre-deploy migration to succeed.
2. Confirm the worker deployed the same commit, then set
   `PORTAL_HEALTH_ENABLED=true` on the existing worker and restart it.
3. Verify the first `portal_health_runs` row and provider acceptance if it found
   issues. Pause the old local Codex automation after the hosted monitor is live.

The monitor cannot report a total worker/database outage through that same worker
or database. Keep Render service-failure notifications enabled for this case.
This is a rule-based monitor, not a hosted autonomous Codex agent.

## Reliability checks

The same enable flag starts a separate five-minute scan (state row 2).
It checks the portal, unfinished or failed requests, stalled worker jobs and
aging blackout reports. Blackout alerts wait one hour after the last successful refresh or first observed missing report. The 15-minute freshness limit for displayed counts is unchanged. Critical
alerts are claimed before sending and suppressed while the same issue persists.
The eight-hour scan (row 1) retains its own schedule and repair rules.

The worker runs email, employee sync, submissions, approvals, cleanup and
verification independently. Two time-off consumers share per-stand PostgreSQL
transaction locks. Report reads run two ranges at a time and split temporary
failures at most twice. Final approval still checks live capacity.

Every five minutes in live write mode a separate job reads uncertain approvals.
It can mark time off reconciled only with a known request ID and matching approval.
Weekly changes require a completed operation journal, unchanged timeline, and
matching event IDs and schedule. It never resends a WIW write. Ambiguous records
remain for review. This job runs independently of the health email flag.

Both services use checksPass for automatic deploys. Keep the Tests workflow
enabled for pushes to main.
