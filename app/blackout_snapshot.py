"""Short-lived, display-only WIW reads. Approval checks always use fresh data."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from threading import Lock
from time import monotonic
from zoneinfo import ZoneInfo

from .config import settings
from .time_off_wiw import read_requests
from .wiw import WIW

_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="blackout-display")
_lock = Lock()
_jobs = {}


def _read(people, first, last):
    api = WIW(deadline=monotonic() + 180)
    zone = ZoneInfo(settings().business_timezone)
    start = datetime.combine(first, time(), zone).isoformat()
    end = datetime.combine(last + timedelta(days=1), time(), zone).isoformat()
    # Keep only fields used in capacity checks for this stand.
    ids = {wid for _, wid in people}
    fields = ('user_id', 'user_status', 'status', 'start_time', 'end_time')
    external = [{k: item[k] for k in fields if k in item}
                for item in read_requests(api, first, last) if item['user_id'] in ids]

    def read_person(person):
        uid, wid = person
        return ('events', uid), api.read(wid, start, end)['availabilityevents']

    with ThreadPoolExecutor(max_workers=4) as readers:
        events = dict(readers.map(read_person, people))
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
