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
