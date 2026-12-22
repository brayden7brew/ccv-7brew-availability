from datetime import datetime, timedelta, timezone
import time

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app import blackout_snapshot as reports, portal_health as health
from app.auto_reconcile import reconcile_once
from app.config import settings
from app.models import Audit, Blackout, Change, TimeOffSettings, WeeklySchedule
from app.time_off import lock_stand
from app.weekly import local_today
from app.wiw import WIWError


@pytest.fixture
def live(db, monkeypatch):
    monkeypatch.setattr(settings(), 'wiw_mode', 'live')
    monkeypatch.setattr(settings(), 'dry_run', False)
    db.add(TimeOffSettings(id=1, enabled=True, everyone=True))
    db.commit()
    return sessionmaker(db.bind, expire_on_commit=False)


def test_split_transient_report_preserves_failed_half(db, live, monkeypatch):
    first = local_today() + timedelta(days=2)
    last = first + timedelta(days=1)
    rows = [Blackout(day=d, location='North', period='all_day', maximum=3,
                     explanation='Busy', wiw_snapshot={'checked': 1}) for d in (first, last)]
    db.add_all(rows)
    db.commit()
    calls = []
    def read(people, start, end):
        calls.append((start, end))
        if start != end:
            raise WIWError('Gateway', reason='http_error', http_status=504)
        if start == last:
            raise WIWError('Forbidden', reason='http_error', http_status=403)
        return 0, ([], {('events', uid): [] for uid, _ in people})
    monkeypatch.setattr(time, 'sleep', lambda _: None)
    monkeypatch.setattr(reports, '_read', read)
    reports.refresh_reports(live)
    assert calls == [(first,last), (first,first), (last,last)]
    db.expire_all()
    assert rows[0].wiw_snapshot['checked'] > 1
    assert rows[1].wiw_snapshot == {'checked': 1}


def test_critical_scan_independent_and_deduplicated(db, live, monkeypatch):
    monkeypatch.setattr(settings(), 'portal_health_enabled', True)
    monkeypatch.setattr(settings(), 'email_enabled', True)
    at = datetime.now(timezone.utc)
    sent = []
    assert health.check_once(live, sent.append, at, lambda: '') == 'checked'
    def run(minutes, message='unreachable'):
        return health.check_once(live, sent.append, at+timedelta(minutes=minutes),
                                 lambda: message, critical=True)
    assert run(0) == 'sent'
    assert run(4) == 'not_due'
    assert run(5) == 'checked'
    assert run(10, '') == 'checked'
    assert run(15) == 'sent'
    assert len(sent) == 2


def test_postgres_stand_lock(db, live):
    if db.bind.dialect.name != 'postgresql':
        pytest.skip('PostgreSQL advisory locks')
    with live() as a, live() as b:
        assert lock_stand(a, 'North')
        assert not lock_stand(b, 'North', wait=False)
        assert lock_stand(b, 'South', wait=False)
        a.rollback()
        assert lock_stand(b, 'North', wait=False)


def uncertain(db, action, proposed):
    row = Change(action=action, employee_id=1, manager_id=2, wiw_user_id=1,
                 location='North', status='needs_reconciliation', dry_run=False,
                 before={'timeline_ids': []}, proposed=proposed,
                 read_start='2030-01-01', read_end='2030-02-01')
    db.add(row)
    db.flush()
    return row


def log(db, row, event, **data):
    db.add(Audit(change_id=row.id, actor_id=2, event=event, details=data))
    db.flush()


def test_only_confirm_known_id_and_both_statuses(db, live):
    proposed = dict(start='2030-01-02T08:00:00-05:00', end='2030-01-02T10:00:00-05:00', full_day=False)
    row = uncertain(db, 'time_off', proposed)
    payload = dict(user_id=1, account_id=settings().wiw_account_id, type_id=5, paid=False,
                   status=2, user_status=2, start_time=proposed['start'], end_time=proposed['end'])
    log(db, row, 'operation_started', payload=payload)
    db.commit()
    current = dict(payload, id=24)
    calls = []
    class API:
        def __init__(self, **kwargs): pass
        def call(self, method, path):
            calls.append((method, path))
            return {'request': current}
    assert reconcile_once(live, API) == 0 and not calls
    log(db, row, 'time_off_created', id=24)
    db.commit()
    for key, value in [('status', 0), ('id', 25), ('end_time', proposed['start']), ('user_id', 3)]:
        current[key] = value
        assert reconcile_once(live, API) == 0
        current.update(payload, id=24)
    assert reconcile_once(live, API) == 1
    assert reconcile_once(live, API) == 0
    assert calls == [('GET', '/2/requests/24')] * 5
    db.refresh(row)
    assert row.status == 'reconciled_applied' and row.event_id == 24


def test_week_requires_journal_identity_and_exact_plan(db, live):
    row = uncertain(db, 'weekly', dict(effective_date='2030-01-02', days=[]))
    event = dict(type=1, start_time='2030-01-02T08:00:00-05:00', end_time='2030-01-02T10:00:00-05:00')
    log(db, row, 'approved', dry_run=False, weekly_schedule=row.proposed,
        operations=[dict(action='create', payload=event)])
    log(db, row, 'operation_succeeded', index=0, response={'availabilityevent': dict(event, id=10)})
    log(db, row, 'handover_verified', retained_external_events=[])
    log(db, row, 'write_uncertain', final_verification=True)
    db.commit()
    current = dict(event, id=11)
    class API:
        def __init__(self, **kwargs): pass
        def read(self, *args): return {'availabilityevents': [current]}
    assert reconcile_once(live, API) == 0
    current.update(id=10, type=2)
    assert reconcile_once(live, API) == 0
    current.update(type=1)
    assert reconcile_once(live, API) == 1
    assert reconcile_once(live, API) == 0
    assert db.scalar(select(WeeklySchedule.change_id)) == row.id


def test_imported_request_only_exact_approval(db, live):
    row = uncertain(db, 'time_off', dict(start='2030-01-02T00:00:00-05:00',
        end='2030-01-03T00:00:00-05:00', full_day=True))
    original = dict(id=91, user_id=1, account_id=settings().wiw_account_id, type_id=5, paid=False,
                    start_time=row.proposed['start'], end_time='2030-01-02T23:59:59-05:00',
                    days_requested=1, status=0, user_status=0)
    row.event_id = 91
    row.before = dict(wiw_import=True, request=original)
    log(db, row, 'operation_started', action='update_time_off', wiw_id=91, status=2)
    db.commit()
    current = dict(original, status=2, user_status=2, days_requested=2)
    class API:
        def __init__(self, **kwargs): pass
        def call(self, method, path):
            assert (method, path) == ('GET', '/2/requests/91')
            return {'request': current}
    assert reconcile_once(live, API) == 0
    current['days_requested'] = 1
    assert reconcile_once(live, API) == 1
