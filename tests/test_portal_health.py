from datetime import datetime, timedelta, timezone
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from app import portal_health as health
from app.models import Change, Audit, EmailOutbox, PortalHealthRun, User

AT = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)


def setup(monkeypatch, db):
    cfg = health.settings().model_copy(update={'portal_health_enabled': True, 'email_enabled': True,
        'public_base_url': 'https://portal.example', 'shift_watch_enabled': False})
    monkeypatch.setattr(health, 'settings', lambda: cfg)
    return sessionmaker(bind=db.get_bind(), expire_on_commit=False)


def change(db, status='pending'):
    row=Change(employee_id=1,location='North',wiw_user_id=1,action='weekly',
        proposed={'effective_date':'2026-12-20'},before={},read_start='',read_end='',status=status,created=AT)
    db.add(row); db.commit(); return row.id


def test_failure_escalates_without_changing_request_and_deduplicates(db, monkeypatch):
    factory=setup(monkeypatch,db); ident=change(db,'needs_reconciliation'); sent=[]
    assert health.check_once(factory,sent.append,AT,lambda:'')=='sent'
    assert sent[0].recipient=='brayden@rva7brew.com'
    assert f'request #{ident}' in sent[0].body
    assert health.check_once(factory,sent.append,AT+timedelta(hours=7),lambda:'')=='not_due'
    assert health.check_once(factory,sent.append,AT+timedelta(hours=8),lambda:'')=='checked'
    db.expire_all(); assert db.get(Change,ident).status=='needs_reconciliation'
    assert len(sent)==1


def test_only_never_sent_missing_address_messages_requeued(db,monkeypatch):
    factory=setup(monkeypatch,db); ident=change(db)
    u=db.get(User,1); u.notification_email='employee@example.com'
    for attempt,event in [(0,'submitted'),(1,'approved')]:
        db.add(EmailOutbox(change_id=ident,recipient_id=1,event=event,recipient='',subject='test',body='test',
            status='missing_address',attempts=attempt,next_attempt=AT))
    db.commit(); sent=[]
    health.check_once(factory,sent.append,AT,lambda:'')
    db.expire_all(); rows=db.scalars(select(EmailOutbox).order_by(EmailOutbox.id)).all()
    assert [r.status for r in rows]==['queued','missing_address']
    assert len(db.scalar(select(PortalHealthRun)).repairs)==1
    assert len(sent)==1


def test_fresh_queue_is_not_stuck_but_old_queue_is(db,monkeypatch):
    factory=setup(monkeypatch,db); ident=change(db,'queued'); sent=[]
    assert health.check_once(factory,sent.append,AT,lambda:'')=='checked'
    assert health.check_once(factory,sent.append,AT+timedelta(hours=8),lambda:'')=='sent'
    assert db.get(Change,ident).status=='queued'


def test_send_uncertainty_is_recorded_without_immediate_replay(db,monkeypatch):
    factory=setup(monkeypatch,db); change(db,'conflict'); calls=[]
    def sender(item):
        calls.append(item); raise TimeoutError()
    assert health.check_once(factory,sender,AT,lambda:'')=='needs_review'
    assert health.check_once(factory,sender,AT+timedelta(minutes=5),lambda:'')=='not_due'
    row=db.scalar(select(PortalHealthRun)); assert row.delivery=='needs_review'
    assert len(calls)==1


def test_failure_does_not_prevent_later_scan(db,monkeypatch):
    factory=setup(monkeypatch,db); sent=[]
    def broken(): raise ValueError('secret provider body')
    assert health.check_once(factory,sent.append,AT,broken)=='sent'
    assert 'secret' not in sent[0].body
    assert health.check_once(factory,sent.append,AT+timedelta(hours=8),lambda:'')=='checked'


def test_resolved_then_recurring_issue_alerts_again(db,monkeypatch):
    factory=setup(monkeypatch,db); sent=[]
    health.check_once(factory,sent.append,AT,lambda:'Portal unavailable')
    health.check_once(factory,sent.append,AT+timedelta(hours=8),lambda:'')
    health.check_once(factory,sent.append,AT+timedelta(hours=16),lambda:'Portal unavailable')
    assert len(sent)==2


def test_disabled_does_not_read_or_send(db,monkeypatch):
    cfg=health.settings().model_copy(update={'portal_health_enabled':False})
    monkeypatch.setattr(health,'settings',lambda:cfg)
    def unexpected(*args): raise AssertionError('must not run')
    assert health.check_once(unexpected,unexpected,AT,unexpected)=='disabled'


def test_full_blackouts_silent_until_new_technical_failure(db, monkeypatch):
    factory = setup(monkeypatch, db)
    sent = []
    ids = []
    for details in ({'reason': 'blackout_full'},
                    {'message': '2027-01-01: Whole day · 5 AM–11 PM is full (10 allowed). Holiday'}):
        ident = change(db, 'approval_failed')
        ids.append(ident)
        db.get(Change, ident).action = 'time_off'
        db.add(Audit(change_id=ident, event='approval_failed', details=details, created=AT))
        db.commit()
    for critical in (True, False):
        assert health.check_once(factory, sent.append, AT+timedelta(minutes=10),
                                 lambda: '', critical=critical) == 'checked'
    assert not sent
    assert all(db.get(Change, ident).status == 'approval_failed' for ident in ids)
    db.add(Audit(change_id=ids[0], event='approval_failed', details={'reason': 'timeout'},
                 created=AT+timedelta(hours=1)))
    db.get(Change, ids[1]).status = 'needs_reconciliation'
    db.commit()
    for critical in (True, False):
        assert health.check_once(factory, sent.append, AT+timedelta(hours=9),
                                 lambda: '', critical=critical) == 'sent'
        assert all(f'#{ident} ' in sent[-1].body or f'#{ident}:' in sent[-1].body for ident in ids)


def test_blackout_email_waits_one_hour_and_resets_on_refresh(db, monkeypatch):
    from app.models import Blackout, TimeOffSettings
    from app.weekly import local_today
    factory = setup(monkeypatch, db)
    monkeypatch.setattr(health, '_missing_since', {})
    db.add(TimeOffSettings(id=1, enabled=True, everyone=True))
    rows = [Blackout(location=stand, day=local_today(), period='all_day', maximum=10,
                     explanation='Holiday', wiw_snapshot=snapshot)
            for stand, snapshot in [('North', {'checked': AT.timestamp()}), ('South', None)]]
    db.add_all(rows)
    db.commit()
    sent = []

    def check(minutes):
        return health.check_once(factory, sent.append, AT+timedelta(minutes=minutes),
                                 lambda: '', critical=True)

    assert check(0) == 'checked'
    assert check(15) == 'checked'
    assert check(55) == 'checked'
    assert not sent
    assert check(60) == 'sent'
    assert 'past hour: 2' in sent[0].body
    assert check(65) == 'checked'
    for row in rows:
        row.wiw_snapshot = {'checked': (AT+timedelta(minutes=70)).timestamp()}
    db.commit()
    assert check(70) == 'checked'
    assert check(125) == 'checked'
    assert check(130) == 'sent'
    assert len(sent) == 2
