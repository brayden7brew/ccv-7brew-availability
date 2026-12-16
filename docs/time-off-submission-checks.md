# Background time-off submission checks

Submitting time off performs local validation and saves the employee's dates and
reason without making When I Work requests. Dates with no blackout proceed to
manager review immediately. A zero-cap blackout is rejected locally. Other
blackout dates are saved as `submission_check` and displayed as “Checking blackout
limits.” The employee can leave immediately or delete the saved request.

The existing Render worker validates these submissions using read-only WIW calls.
It gives each check a 120-second network budget, retries failed reads after one
minute, and uses a five-minute durable lease for recovery after a restart. A
successful check moves the request to `pending`; a full blackout moves it to
`submission_blocked`. Neither state approves time off or writes to WIW. Existing
leadership blackout override permissions also apply to blocked submissions.

Network work does not hold the global approval/settings lock. Before finalizing,
the worker replays the fetched data under a short lock, rechecking current local
reservations and blackout settings. Changed inputs that require another fetch
cause a retry. A deleted request or a claim replaced by another worker cannot be
resurrected. The approval worker still checks capacity before writing to WIW.

The health monitor reports checks unfinished after an hour and submissions needing
review because account mappings/access or dates changed. Original submission dates
remain intact. Requests that failed before this release were never saved and must
be submitted again; the portal cannot recover their dates from the screenshots.
