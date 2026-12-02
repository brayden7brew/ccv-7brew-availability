from datetime import timedelta
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
import pytest
from app.models import User,Change,Scope,TimeOffSettings,EmailOutbox,now
from app.time_off import can_review,process_time_off
from app.time_off_policy import BRENDA_WIW_ID, LEADERSHIP_WIW_IDS
from app.notifications import enqueue_notifications
from app.config import settings
from test_portal import sign_in


def setup(db):
    brenda=db.get(User,2);brenda.wiw_user_id=BRENDA_WIW_ID;brenda.name='Brenda Creamer'
    db.add(TimeOffSettings(id=1,enabled=True,everyone=True));db.commit()
    return brenda


def request(db,uid=1,created=None):
    person=db.get(User,uid)
    row=Change(employee_id=uid,wiw_user_id=person.wiw_user_id,location=person.location,
        secondary_location='',action='time_off',status='pending',before={},
        proposed={'start':'2030-01-01T00:00:00-05:00','end':'2030-01-02T00:00:00-05:00','full_day':True},
        read_start='2030-01-01',read_end='2030-01-02',employee_note='Trip',created=created or now())
    db.add(row);db.commit();return row


@pytest.mark.parametrize('role,wid',[('manager',1),('admin',1)]+[('employee',wid) for wid in LEADERSHIP_WIW_IDS])
def test_only_brenda_can_decide_leadership_even_admin_cannot(client,db,role,wid):
    brenda=setup(db);person=db.get(User,1);person.role=role;person.wiw_user_id=wid
    other=db.get(User,3);other.role='admin';db.add(Scope(manager_id=3,location='North'));db.commit()
    row=request(db)
    assert can_review(db,brenda,row)
    assert not can_review(db,person,row) and not can_review(db,other,row)
    csrf=sign_in(client,'other@test.local')
    assert client.get(f'/time-off/{row.id}').status_code==404
    for decision in ('approve','reject'):
        assert client.post(f'/time-off/{row.id}/decision',data={'csrf':csrf,'decision':decision}).status_code==403
    assert db.get(Change,row.id).status=='pending'


def test_submission_email_goes_only_to_brenda(db,monkeypatch):
    brenda=setup(db);db.get(User,1).role='manager'
    other=db.get(User,3);other.role='admin';db.add(Scope(manager_id=3,location='North'));db.commit()
    row=request(db);monkeypatch.setattr(settings(),'email_enabled',True)
    enqueue_notifications(db,row,'submitted');db.flush()
    assert list(db.scalars(select(EmailOutbox.recipient_id)))==[brenda.id]


def test_worker_rejects_old_unauthorized_queued_approval(db):
    setup(db);db.get(User,1).role='manager'
    other=db.get(User,3);other.role='admin';db.add(Scope(manager_id=3,location='North'));db.commit()
    row=request(db);row.status='queued';row.manager_id=3;row.dry_run=settings().dry_run;db.commit()
    def forbidden(): raise AssertionError('Must not contact WIW')
    assert process_time_off(sessionmaker(db.bind,expire_on_commit=False),forbidden)==1
    db.expire_all();assert db.get(Change,row.id).status=='approval_failed'


def test_brenda_groups_requests_and_shows_all_in_submission_order(client,db):
    setup(db);db.get(User,3).role='employee';db.get(User,3).wiw_user_id=53152298;db.commit()
    leader=request(db,3)
    for i in range(105): request(db,1,now()-timedelta(days=106-i))
    csrf=sign_in(client,'manager@test.local');html=client.get('/time-off').text
    assert 'Manager &amp; leadership time-off requests' in html
    assert 'Employee time-off requests (105)' in html
    assert '<details class="card employee-time-off">' in html
    assert html.index(f'href="/time-off/{leader.id}"') < html.index('Employee time-off requests (105)')
    assert html.index('href="/time-off/106"') < html.index('href="/time-off/2"')
    assert html.count('class="card request"')==106
