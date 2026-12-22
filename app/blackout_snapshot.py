"""Precompute WIW absences. Final checks never rely on cached headcounts."""
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from threading import Lock
from time import monotonic
from zoneinfo import ZoneInfo

from .config import settings
from .time_off_wiw import read_requests
from .wiw import WIW, WIWError

_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="blackout-display")
_lock = Lock()
_jobs = {}
REPORT_DAYS = 28


def _read(people, first, last):
    """One manager-level availability report plus paginated time off per date range."""
    from .wiw import WIWError
    api = WIW(deadline=monotonic() + 150, report_timeout=90)
    zone = ZoneInfo(settings().business_timezone)
    ids = {wid: uid for uid, wid in people}
    events = {('events', uid): [] for uid in ids.values()}
    if settings().wiw_mode == 'demo' or not ids:
        return monotonic(), ([], events)
    cursor = first
    while cursor <= last:
        boundary = min(last + timedelta(days=1), cursor + timedelta(days=REPORT_DAYS))
        result = api.call('GET', '/2/availabilityevents', params={
            'include_all': 'true', 'start': datetime.combine(cursor, time(), zone).isoformat(),
            'end': datetime.combine(boundary, time(), zone).isoformat()})
        items = result.get('availabilityevents')
        if not isinstance(items, list) or result.get('more'):
            raise WIWError('Incomplete availability report.')
        for item in items:
            if (not isinstance(item, dict) or item.get('account_id') != settings().wiw_account_id
                    or type(item.get('user_id')) is not int or item.get('type') not in (1, 2)):
                raise WIWError('Unexpected availability report record.')
            if item['user_id'] in ids and item['type'] == 1:
                fields = ('type','start_time','end_time','all_day','recurrence')
                events['events', ids[item['user_id']]].append({k:item[k] for k in fields if k in item})
        cursor = boundary
    fields = ('user_id', 'user_status', 'status', 'start_time', 'end_time')
    external = [{k: item[k] for k in fields if k in item}
                for item in read_requests(api, first, last) if item['user_id'] in ids]
    return monotonic(), (external, events)


def snapshot(location, people, first, last):
    # Share a single read per stand across managers. Never send a DB session
    # to the background thread or hold a web request open while WIW responds.
    key = (people, first, last)
    with _lock:
        now = monotonic()
        for stand, (_, job) in list(_jobs.items()):
            if job.done() and not job.exception() and now - job.result()[0] > 120:
                del _jobs[stand]
        existing = _jobs.get(location)
        if existing is None or existing[0] != key:
            if existing:
                existing[1].cancel()
            _jobs[location] = (key, _pool.submit(_read, *key))
            return None
        job = existing[1]
        if not job.done():
            return None
        if job.exception():
            del _jobs[location]
        return job.result()[1]


# Store only the two groups of IDs, never WIW event bodies or employee notes.
# Portal approvals are added at read time, including while WIW sync is pending.
REFRESH_SECONDS = 5 * 60
MAX_AGE = 15 * 60


def identity(row, people):
    import hashlib
    roster = sorted((p.id, p.wiw_user_id) for p in people)
    return [settings().wiw_mode, settings().wiw_account_id, row.location, row.day.isoformat(),
            row.period, hashlib.sha256(str(roster).encode()).hexdigest()]


def valid(row, people, age=MAX_AGE):
    from time import time as timestamp
    saved = row.wiw_snapshot or {}
    return (saved.get('key') == identity(row, people)
            and 0 <= timestamp() - saved['checked'] < age)


def local_counts(db, rows):
    """Return exact recent totals, or a lower bound from local approvals on cold starts."""
    from collections import defaultdict
    from sqlalchemy import select
    from .models import User, WeeklySchedule
    from .time_off import blackout_interval, reservations, overlaps, closing_hour
    from .weekly import blocked
    if not rows:
        return {}
    roster = defaultdict(list)
    locations = {}
    for person in db.execute(select(User.id, User.wiw_user_id, User.location).where(
            User.active.is_(True), User.location.in_({r.location for r in rows}))):
        roster[person.location].append(person)
        locations[person.id] = person.location
    bookings = defaultdict(list)
    for uid, period in reservations(db, list(locations)):
        bookings[locations[uid]].append((uid, period))
    # A newly created date can already be full before the first WIW report.
    # Use approved portal schedules as a fallback only until that report arrives.
    ready = {r.id for r in rows if valid(r, roster[r.location])}
    cold = {r.location for r in rows if r.id not in ready}
    schedules = defaultdict(list)
    if cold:
        ids = [uid for uid, location in locations.items() if location in cold]
        for schedule in db.scalars(select(WeeklySchedule).where(
                WeeklySchedule.employee_id.in_(ids), WeeklySchedule.dry_run == settings().dry_run,
                WeeklySchedule.effective_date <= max(r.day for r in rows)
        ).order_by(WeeklySchedule.effective_date.desc(), WeeklySchedule.id.desc())):
            schedules[schedule.employee_id].append(schedule)
    result = {}
    for row in rows:
        verified = row.id in ready
        saved = row.wiw_snapshot if verified else {}
        unavailable = set(saved.get('unavailable', []))
        if not verified:
            for person in roster[row.location]:
                profile = next((s for s in schedules[person.id] if s.effective_date <= row.day), None)
                if profile:
                    day = profile.days[(row.day.weekday()+1) % 7]
                    if any(lo <= 300 and hi >= closing_hour(row.day)*60 for lo, hi in blocked(day)):
                        unavailable.add(person.id)
        approved = set(saved.get('approved', []))
        a, b = blackout_interval(row)
        approved.update(uid for uid, period in bookings[row.location] if overlaps(a, b, *period))
        result[row.id] = dict(used=len(unavailable | approved), maximum=row.maximum,
                              approved=len(approved), unavailable=len(unavailable),
                              both=len(unavailable & approved), verified=verified)
    return result


def refresh_reports(factory):
    from collections import defaultdict
    from time import time as timestamp
    from sqlalchemy import select, update
    from .models import Blackout, User, TimeOffSettings
    from .weekly import local_today
    from .time_off import wiw_groups
    roster = defaultdict(list)
    with factory() as db:
        parallel = db.get_bind().dialect.name == "postgresql"
        state = db.get(TimeOffSettings, 1)
        if not state or not state.enabled:
            return
        rows = db.scalars(select(Blackout).where(
            Blackout.day >= local_today()).order_by(Blackout.day)).all()
        if not rows:
            return
        for p in db.execute(select(User.id, User.wiw_user_id, User.location).where(
                User.active.is_(True), User.location.in_({r.location for r in rows}))):
            roster[p.location].append(p)
        due = [r for r in rows if not valid(r, roster[r.location], REFRESH_SECONDS)]
    # Group nearby dates across stands. Skip empty months between holidays.
    batches = []
    while due:
        boundary = due[0].day + timedelta(days=REPORT_DAYS)
        batch = [r for r in due if r.day < boundary]
        due = due[len(batch):]
        batches.append(batch)

    def refresh(batch, depth=0):
        people = [(p.id, p.wiw_user_id) for loc in {r.location for r in batch} for p in roster[loc]]
        checked = timestamp()
        try:
            _, (external, events) = _read(people, batch[0].day, batch[-1].day)
        except Exception as exc:
            transient = isinstance(exc, WIWError) and (
                exc.reason in ('timeout', 'connection_error')
                or exc.http_status in (408, 500, 502, 503, 504))
            if transient and depth < 2:
                from time import sleep
                sleep(2 ** depth)
                dates = sorted({r.day for r in batch})
                if len(dates) > 1:
                    middle = dates[len(dates) // 2]
                    refresh([r for r in batch if r.day < middle], depth + 1)
                    return refresh([r for r in batch if r.day >= middle], depth + 1)
                if depth == 0:
                    return refresh(batch, depth + 1)
            logging.warning("Blackout report failed for %s (%s)", batch[0].day, getattr(exc, "reason", type(exc).__name__))
            return
        updates = []
        for row in batch:
            group = roster[row.location]
            try:
                unavailable, approved = wiw_groups(group, None, row, external, events)
            except Exception as exc:
                logging.warning("Blackout %s could not be counted (%s)", row.id, type(exc).__name__)
                continue
            updates.append((row, dict(key=identity(row, group), checked=checked,
                                      unavailable=sorted(unavailable), approved=sorted(approved))))
        with factory() as db:
            for row, value in updates:
                db.execute(update(Blackout).where(Blackout.id == row.id, Blackout.day == row.day,
                    Blackout.location == row.location, Blackout.period == row.period).values(wiw_snapshot=value))
            db.commit()

    # Separate DB sessions per batch. SQLite tests share one connection.
    if parallel and len(batches) > 1:
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="wiw-report") as pool:
            list(pool.map(refresh, batches))
    else:
        for batch in batches:
            refresh(batch)


def start_thread():
    from threading import Thread
    from time import sleep
    from .db import SessionLocal

    def run():
        while True:
            try:
                refresh_reports(SessionLocal)
            except Exception as exc:
                logging.warning("Blackout refresh unavailable (%s)", type(exc).__name__)
            sleep(60)

    Thread(target=run, daemon=True, name='blackout-refresh').start()
