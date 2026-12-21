from copy import deepcopy
from datetime import datetime,time,timedelta
from zoneinfo import ZoneInfo
import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from app.config import settings
from app.models import User,Change,Audit,EmailOutbox,TimeOffSettings
from app.time_off_import import import_requests
from app.time_off import process_time_off
from app.weekly import local_today
from app.wiw import WIWError
from test_portal import sign_in


class API:
    def __init__(self, full=True):
        start=datetime.combine(local_today()+timedelta(days=20),time(),ZoneInfo('America/New_York'))
        if not full: start+=timedelta(hours=16)
        end=start+timedelta(days=2,seconds=-1) if full else start.replace(hour=23,minute=59)
        self.record={'id':901,'account_id':settings().wiw_account_id,'user_id':1,'type_id':888,
            'type_label':'Salaried PTO','paid':False,'status':0,'user_status':0,'is_all_day':int(full),
            'start_time':start.isoformat(),'end_time':end.isoformat(),'created_at':datetime.now().astimezone().isoformat()}
        self.calls=[];self.fail=None
    def call(self,method,path,**kwargs):
        self.calls.append((method,path,kwargs))
        assert path=='/2/requests/901'
        if method=='PUT':
            assert kwargs['payload'] in ({'status':1},{'status':2},{'status':4})
            if self.fail=='write': raise WIWError('Timeout')
            self.record.update(status=kwargs['payload']['status'],user_status=kwargs['payload']['status'])
            if self.fail=='changed': self.record['type_id']=999
        if method=='GET' and self.fail=='readback' and self.record['status']!=0: raise WIWError('Timeout')
        return {'request':deepcopy(self.record),'messages':[
            {'user_id':1,'request_id':901,'actor':0,'content':'Family trip'},
            {'user_id':2,'request_id':901,'actor':0,'content':'Manager message'}]}


@pytest.fixture
def ready(db,monkeypatch):
    monkeypatch.setattr(settings(),'dry_run',False)
    monkeypatch.setattr(settings(),'wiw_mode','live')
    db.get(User,2).role='admin'
    db.add(TimeOffSettings(id=1,enabled=True,everyone=True))
    db.commit()
    return db.get(User,2)


@pytest.mark.parametrize('full',[True,False])
def test_import_preview_preserves_details_and_is_idempotent(db,ready,full):
    api=API(full)
    assert import_requests(db,ready,[901],api)[0]['result']=='ready'
    assert not db.scalar(select(Change.id))
    import_requests(db,ready,[901],api,apply=True)
    change=db.scalar(select(Change))
    assert change.status=='pending' and change.event_id==901
    assert change.proposed['full_day']==full
    assert change.employee_note=='Family trip'
    assert change.before['request']['type_id']==888
    assert change.before['request']['end_time']==api.record['end_time']
    assert import_requests(db,ready,[901],api,apply=True)[0]['result']=='already linked'
    assert len(list(db.scalars(select(Change))))==1
    assert not db.scalar(select(EmailOutbox.id))
    assert all(call[0]=='GET' for call in api.calls)


@pytest.mark.parametrize('decision,target',[('approve',2),('reject',4)])
@pytest.mark.parametrize('failure',[None,'write','readback','changed','stale'])
def test_decision_updates_original_and_never_replays(client,db,ready,monkeypatch,decision,target,failure):
    api=API();import_requests(db,ready,[901],api,apply=True)
    change=db.scalar(select(Change));csrf=sign_in(client,'manager@test.local')
    monkeypatch.setattr('app.time_off.WIW',lambda:api)
    response=client.post(f'/time-off/{change.id}/decision',data={'csrf':csrf,'decision':decision},follow_redirects=False)
    assert response.status_code==303 and change.status=='queued'
    api.fail=failure
    if failure=='stale': api.record['user_status']=api.record['status']=1
    factory=sessionmaker(db.bind,expire_on_commit=False)
    assert process_time_off(factory,lambda:api)==1
    db.expire_all()
    expected=('applied' if target==2 else 'rejected') if failure is None else 'approval_failed' if failure=='stale' else 'needs_reconciliation'
    assert db.get(Change,change.id).status==expected
    writes=[c for c in api.calls if c[0]!='GET']
    assert len(writes)==(0 if failure=='stale' else 1)
    assert not any(c[0]=='POST' for c in api.calls)
    assert process_time_off(factory,lambda:api)==0


@pytest.mark.parametrize('mutation',['inactive','account','status','overlap'])
def test_invalid_import_does_not_create_request(db,ready,mutation):
    api=API()
    if mutation=='inactive': db.get(User,1).active=False;db.commit()
    if mutation=='account': api.record['account_id']=-1
    if mutation=='status': api.record['status']=2
    if mutation=='overlap':
        import_requests(db,ready,[901],api,apply=True)
        change=db.scalar(select(Change));change.event_id=None;change.status='applied';db.commit()
        result=import_requests(db,ready,[901],api,apply=True)
        assert result[0]['result']=='overlap; skipped'
        assert len(list(db.scalars(select(Change))))==1
        return
    with pytest.raises(ValueError): import_requests(db,ready,[901],api,apply=True)
    assert not db.scalar(select(Change.id))


def test_exact_pending_duplicate_is_linked_without_new_submission(db,ready):
    api=API();import_requests(db,ready,[901],api,apply=True)
    change=db.scalar(select(Change));change.event_id=None;change.before={};change.employee_note='Portal reason';db.commit()
    report=import_requests(db,ready,[901],api)
    assert report[0]['result']=='ready to link' and change.event_id is None
    report=import_requests(db,ready,[901],api,apply=True)
    assert report[0]['result']=='linked'
    assert len(list(db.scalars(select(Change))))==1
    assert change.status=='pending' and change.event_id==901
    assert 'Portal reason' in change.employee_note and 'Family trip' in change.employee_note


def test_imported_approval_timeout_queues_then_updates_original(client,db,ready,monkeypatch):
    api=API();import_requests(db,ready,[901],api,apply=True)
    change=db.scalar(select(Change))
    from app.time_off import check_capacity
    def timeout(*args,**kwargs): raise WIWError('Slow WIW',reason='timeout')
    monkeypatch.setattr('app.time_off.check_capacity',timeout)
    csrf=sign_in(client,'manager@test.local')
    response=client.post(f'/time-off/{change.id}/decision',data={'csrf':csrf,'decision':'approve'},follow_redirects=False)
    assert response.status_code==303
    db.refresh(change);assert change.status=='queued'
    assert not any(method!='GET' for method,_,_ in api.calls)
    monkeypatch.setattr('app.time_off.check_capacity',check_capacity)
    assert process_time_off(sessionmaker(db.bind,expire_on_commit=False),lambda:api)==1
    db.refresh(change);assert change.status=='applied'
    writes=[(method,path) for method,path,_ in api.calls if method!='GET']
    assert writes==[('PUT','/2/requests/901')]


@pytest.mark.parametrize('reviewer_wid',[52936913,53073997])
@pytest.mark.parametrize('failed',[False,True])
def test_leadership_blackout_override_updates_original(client,db,ready,monkeypatch,reviewer_wid,failed):
    ready.wiw_user_id=reviewer_wid;db.get(User,1).role='manager';db.commit()
    api=API();import_requests(db,ready,[901],api,apply=True)
    change=db.scalar(select(Change))
    if failed:
        change.status='approval_failed'
        db.add(Audit(change_id=change.id,actor_id=ready.id,event='approval_failed',details={
            'message':'2027-05-29: Whole day · 5 AM–11 PM is full (10 allowed). Memorial Day'}))
        db.commit()
    csrf=sign_in(client,'manager@test.local')
    html=client.get(f'/time-off/{change.id}').text
    assert 'Approve despite blackout' in html
    if failed: assert 'Approval blocked by a blackout date.' in html and 'Memorial Day' in html
    def forbidden(*args,**kwargs): raise AssertionError('Explicit override skips only blackout capacity')
    monkeypatch.setattr('app.time_off.check_capacity',forbidden)
    response=client.post(f'/time-off/{change.id}/decision',data={'csrf':csrf,'decision':'approve_override'},follow_redirects=False)
    assert response.status_code==303
    db.refresh(change);assert change.status=='queued'
    assert db.scalar(select(Audit.id).where(Audit.change_id==change.id,Audit.event=='blackout_overridden'))
    assert process_time_off(sessionmaker(db.bind,expire_on_commit=False),lambda:api)==1
    db.refresh(change);assert change.status=='applied'
    assert [(m,p) for m,p,_ in api.calls if m!='GET']==[('PUT','/2/requests/901')]
    # Double-clicks never repeat the approved write.
    client.post(f'/time-off/{change.id}/decision',data={'csrf':csrf,'decision':'approve_override'})
    assert process_time_off(sessionmaker(db.bind),lambda:api)==0


@pytest.mark.parametrize('case',['ordinary_employee','other_admin','self','uncertain','other_failure','lost_permission'])
def test_blackout_override_restrictions(client,db,ready,case):
    ready.wiw_user_id=53073997;db.get(User,1).role='manager';db.commit()
    api=API();import_requests(db,ready,[901],api,apply=True);change=db.scalar(select(Change))
    if case=='ordinary_employee': db.get(User,1).role='employee'
    if case=='other_admin': ready.wiw_user_id=999
    if case=='self': change.employee_id=ready.id
    if case=='uncertain': change.status='needs_reconciliation'
    if case=='other_failure':
        change.status='approval_failed'
        db.add(Audit(change_id=change.id,actor_id=ready.id,event='approval_failed',details={'message':'Network unavailable'}))
    db.commit();csrf=sign_in(client,'manager@test.local')
    if case=='lost_permission':
        client.post(f'/time-off/{change.id}/decision',data={'csrf':csrf,'decision':'approve_override'})
        ready.wiw_user_id=999;db.commit()
        assert process_time_off(sessionmaker(db.bind,expire_on_commit=False),lambda:api)==1
        db.refresh(change);assert change.status=='approval_failed'
    else:
        assert 'Approve despite blackout' not in client.get(f'/time-off/{change.id}').text
        client.post(f'/time-off/{change.id}/decision',data={'csrf':csrf,'decision':'approve_override'})
        db.refresh(change);assert change.status not in ('queued','applied')
    assert not any(m!='GET' for m,_,_ in api.calls)



def test_new_portal_leadership_override_and_missing_failure_details(client,db,ready,monkeypatch):
    from test_time_off import API as CreateAPI
    ready.wiw_user_id=53073997;db.get(User,1).role='manager';db.commit()
    import_requests(db,ready,[901],API(),apply=True);change=db.scalar(select(Change))
    change.before={};change.event_id=None;change.status='approval_failed';db.commit()
    csrf=sign_in(client,'manager@test.local')
    response=client.get(f'/time-off/{change.id}')
    assert response.status_code==200 and 'Approve despite blackout' not in response.text
    change.status='pending';db.commit()
    def forbidden(*args,**kwargs): raise AssertionError('Blackout override must skip capacity')
    monkeypatch.setattr('app.time_off.check_capacity',forbidden)
    assert client.post(f'/time-off/{change.id}/decision',data={'csrf':csrf,'decision':'approve_override'},follow_redirects=False).status_code==303
    api=CreateAPI()
    assert process_time_off(sessionmaker(db.bind,expire_on_commit=False),lambda:api)==1
    db.refresh(change);assert change.status=='applied' and len(api.writes)==1


@pytest.mark.parametrize('mutation',[None,'user_id','type_id','days_requested','user_status'])
def test_existing_wiw_approval_requires_exact_match(client,db,ready,monkeypatch,mutation):
    api=API()
    import_requests(db,ready,[901],api,apply=True)
    change=db.scalar(select(Change))
    csrf=sign_in(client,'manager@test.local')
    monkeypatch.setattr('app.time_off.WIW',lambda:api)
    client.post(f'/time-off/{change.id}/decision',data={'csrf':csrf,'decision':'approve'})
    api.record.update(status=2,user_status=2)
    if mutation: api.record[mutation]=999
    assert process_time_off(sessionmaker(db.bind,expire_on_commit=False),lambda:api)==1
    db.refresh(change)
    assert change.status==('approval_failed' if mutation else 'reconciled_applied')
    assert all(method=='GET' for method,_,_ in api.calls)
