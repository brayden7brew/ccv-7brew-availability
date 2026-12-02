import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from app.models import Change,Audit,User,TimeOffSettings
from app.request_limits import request_usage
from app.time_off import process_time_off
from app.time_off_import import import_requests
from test_portal import sign_in,submit
from test_time_off_import import API,ready


def test_employee_deletes_pending_availability_retains_quota_and_audit(client,db):
    submit(client);row=db.scalar(select(Change));csrf=sign_in(client)
    assert 'Delete my pending request' in client.get(f'/requests/{row.id}').text
    usage=request_usage(db,1)['count']
    response=client.post(f'/requests/{row.id}/withdraw',data={'csrf':csrf},follow_redirects=False)
    assert response.status_code==303
    db.refresh(row);assert row.status=='withdrawn'
    assert request_usage(db,1)['count']==usage
    assert f'href="/requests/{row.id}"' not in client.get('/requests').text
    assert 'Request deleted' in client.get(f'/requests/{row.id}').text
    client.post(f'/requests/{row.id}/withdraw',data={'csrf':csrf})
    assert len(db.scalars(select(Audit).where(Audit.change_id==row.id,Audit.event=='withdrawn')).all())==1
    csrf=sign_in(client,'manager@test.local')
    assert client.post(f'/requests/{row.id}/decision',data={'csrf':csrf,'decision':'approve'}).status_code in (200,409)
    db.refresh(row);assert row.status=='withdrawn'


@pytest.mark.parametrize('status',['queued','applying','applied','rejected','needs_reconciliation','approval_failed'])
def test_only_pending_can_be_deleted(client,db,status):
    submit(client);row=db.scalar(select(Change));row.status=status;db.commit()
    csrf=sign_in(client)
    assert 'Delete my pending request' not in client.get(f'/requests/{row.id}').text
    assert client.post(f'/requests/{row.id}/withdraw',data={'csrf':csrf}).status_code==409
    db.refresh(row);assert row.status==status


def test_owner_and_csrf_required(client,db):
    submit(client);row=db.scalar(select(Change))
    csrf=sign_in(client,'manager@test.local')
    assert 'Delete my pending request' not in client.get(f'/requests/{row.id}').text
    assert client.post(f'/requests/{row.id}/withdraw',data={'csrf':csrf}).status_code==404
    sign_in(client)
    assert client.post(f'/requests/{row.id}/withdraw',data={'csrf':'wrong'}).status_code==403
    db.refresh(row);assert row.status=='pending'


@pytest.mark.parametrize('imported',[False,True])
def test_pending_time_off_withdrawal(client,db,ready,imported):
    api=API();import_requests(db,ready,[901],api,apply=True);row=db.scalar(select(Change))
    if not imported: row.before={};row.event_id=None;db.commit()
    csrf=sign_in(client)
    assert client.post(f'/time-off/{row.id}/withdraw',data={'csrf':csrf},follow_redirects=False).status_code==303
    db.refresh(row);assert row.status==('withdrawal_queued' if imported else 'withdrawn')
    if imported:
        assert 'Deleting' in client.get(f'/time-off/{row.id}').text
        assert process_time_off(sessionmaker(db.bind,expire_on_commit=False),lambda:api)==1
        db.refresh(row);assert row.status=='withdrawn'
        assert [(m,p,k['payload']) for m,p,k in api.calls if m!='GET']==[('PUT','/2/requests/901',{'status':1})]
    assert f'href="/time-off/{row.id}"' not in client.get('/time-off').text
    client.post(f'/time-off/{row.id}/withdraw',data={'csrf':csrf})
    assert process_time_off(sessionmaker(db.bind),lambda:api)==0


@pytest.mark.parametrize('failure',['changed','write','readback'])
def test_imported_cancellation_never_replays_or_cancels_changed_request(client,db,ready,failure):
    api=API();import_requests(db,ready,[901],api,apply=True);row=db.scalar(select(Change))
    csrf=sign_in(client);client.post(f'/time-off/{row.id}/withdraw',data={'csrf':csrf})
    if failure=='changed': api.record.update(status=2,user_status=2)
    else: api.fail=failure
    factory=sessionmaker(db.bind,expire_on_commit=False)
    assert process_time_off(factory,lambda:api)==1
    db.refresh(row);assert row.status==('approval_failed' if failure=='changed' else 'needs_reconciliation')
    assert process_time_off(factory,lambda:api)==0
    assert sum(m=='PUT' for m,_,_ in api.calls)==(0 if failure=='changed' else 1)
