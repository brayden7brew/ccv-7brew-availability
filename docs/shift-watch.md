# Published shift-hours alerts

This monitor runs in the existing email worker and checks When I Work at midnight, 6 a.m., noon and 6 p.m. America/New_York. It emails brayden@rva7brew.com and brenda@rva7brew.com when a published shift for a watched employee changes hours, is removed or reassigned. It covers changes made by any person. A drop or swap request is not an hours change until the shift actually changes.

The monitored active account IDs correspond to Jayleen Medrano, Jason DeSchon, Elijah Croslin, Heidi Brindle, Alie Korver, Miles Adams, Caleb Shumate, and Emma Smith. IDs are intentionally explicit because the roster contains archived duplicate names. Update the list in `app/shift_watch.py` if an account is replaced.

The first scan after the version 2 upgrade takes a fresh baseline without sending past alerts. Existing cancelled alerts remain cancelled. Both `SHIFT_WATCH_ENABLED` and `SHIFT_WATCH_SEND_ENABLED` must be true to send alerts; `EMAIL_ENABLED` must also be true. The switches are off until the deployment is checked. Use `python -m app.shift_watch --status` for checkpoint and queue counts. Never requeue old cancelled alerts without reviewing them.

Checks are read-only against When I Work. Polling can delay notice until the next check, or longer after an outage. Shift histories are limited by When I Work's retention and may omit deleted shift details. Each scan covers shifts from 89 days in the past to the configured future horizon. A changed shift detected during a scan retains its own earlier checkpoint and is retried on a subsequent scan. Unknown or ambiguous assignees are not treated as watched staff.
