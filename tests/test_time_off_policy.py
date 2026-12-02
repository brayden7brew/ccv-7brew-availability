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
def test_unlisted_admin_cannot_decide_leadership(client,db,role,wid):
    brenda=setup(db);person=db.get(User,1);person.role=role;person.wiw_user_id=wid
    other=db.get(User,3);other.role='admin';db.add(Scope(manager_id=3,location='North'));db.commit()
    row=request(db)
    assert can_review(db,brenda,row)
    assert not can_review(db,person,row) and not can_review(db,other,row)
    csrf=sign_in(client,'other@test.local')
    response=client.get(f'/time-off/{row.id}')
    assert response.status_code==200
    assert 'Approve time off' not in response.text
    assert f'href="/time-off/{row.id}"' in client.get('/time-off').text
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


def test_admin_can_view_leadership_outside_scope_without_decision_controls(client,db):
    setup(db);db.get(User,1).role='manager';db.get(User,3).role='admin';db.commit()
    row=request(db);row.location='Outside assigned stands';db.commit()
    sign_in(client,'other@test.local')
    assert f'href="/time-off/{row.id}"' in client.get('/time-off').text
    response=client.get(f'/time-off/{row.id}')
    assert response.status_code==200
    assert 'name="decision"' not in response.text


def test_scoped_manager_cannot_view_other_leadership_request(client,db):
    setup(db);db.get(User,1).role='manager';db.get(User,3).role='manager'
    db.add(Scope(manager_id=3,location='North'));db.commit()
    row=request(db)
    sign_in(client,'other@test.local')
    assert client.get(f'/time-off/{row.id}').status_code==404
    assert f'href="/time-off/{row.id}"' not in client.get('/time-off').text
    sign_in(client,'manager@test.local')
    assert 'Approve time off' in client.get(f'/time-off/{row.id}').text
    sign_in(client,'employee@test.local')
    response=client.get(f'/time-off/{row.id}')
    assert response.status_code==200 and 'name="decision"' not in response.text


@pytest.mark.parametrize('own_request',[False,True])
def test_brayden_can_decide_leadership_but_never_himself(client,db,own_request):
    from app.time_off_policy import BRAYDEN_WIW_ID
    setup(db)
    brayden=db.get(User,3);brayden.role='admin';brayden.wiw_user_id=BRAYDEN_WIW_ID
    db.get(User,1).role='manager';db.commit()
    row=request(db,3 if own_request else 1)
    row.location='Outside assigned stands'
    db.get(User,row.employee_id).location=row.location;db.commit()
    csrf=sign_in(client,'other@test.local')
    response=client.get(f'/time-off/{row.id}')
    assert response.status_code==200
    assert ('Approve time off' in response.text)==(not own_request)
    assert can_review(db,brayden,row)==(not own_request)
    assert can_review(db,db.get(User,2),row)
    if own_request:
        for decision in ('approve','reject'):
            assert client.post(f'/time-off/{row.id}/decision',data={'csrf':csrf,'decision':decision}).status_code==403
        assert db.get(Change,row.id).status=='pending'
    else:
        response=client.post(f'/time-off/{row.id}/decision',data={'csrf':csrf,'decision':'reject'})
        assert response.status_code==200
        db.refresh(row);assert row.status=='rejected'


def test_brenda_cannot_review_herself_brayden_can(db):
    from app.time_off_policy import BRAYDEN_WIW_ID
    brenda=setup(db)
    brayden=db.get(User,3);brayden.role='admin';brayden.wiw_user_id=BRAYDEN_WIW_ID;db.commit()
    row=request(db,2)
    assert not can_review(db,brenda,row)
    assert can_review(db,brayden,row)
