from datetime import datetime,time,timedelta
from zoneinfo import ZoneInfo
import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from app.models import User,Change,Audit,Blackout,TimeOffSettings,EmailOutbox
from app.config import settings
from app.weekly import local_today
from app.time_off import process_time_off,capacity
from app.wiw import WIWError
from test_portal import sign_in

@pytest.fixture
def pilot(db):
    db.add(TimeOffSettings(id=1,enabled=True,everyone=False))
    db.get(User,1).time_off_access=True;db.get(User,2).time_off_access=True
    db.commit()


def data(csrf,days=20,**extra):
    return dict(csrf=csrf,first=(local_today()+timedelta(days=days)).isoformat(),full_day='on',reason='Appointment',**extra)


def request(client,db,**extra):
    token=sign_in(client)
    response=client.post('/time-off',data=data(token,**extra),follow_redirects=False)
    assert response.status_code==303,response.text
    return db.scalar(select(Change).where(Change.action=='time_off'))


def blackout(db,maximum=1,period='morning'):
    row=Blackout(location='North',day=local_today()+timedelta(days=20),period=period,
                 maximum=maximum,explanation='Holiday staffing',evening_end=23)
    db.add(row);db.commit();return row

class API:
    def __init__(self): self.writes=[];self.events={};self.external=[]
    def read(self,uid,*args): return {'availabilityevents':self.events.get(uid,[])}
    def call(self,method,path,**kwargs):
        if path=='/2/requesttypes':
            return {'request-types':[{'id':7,'name':'Hourly Employee Time Off','allow_unpaid':True}]}
        if path=='/2/requests' and method=='GET': return {'requests':self.external,'more':False}
        if path=='/2/requests' and method=='POST':
            self.writes.append(kwargs['payload']);return {'request':{'id':99,**kwargs['payload']}}
        if path=='/2/requests/99': return {'request':{'id':99,**self.writes[-1]}}
        raise AssertionError((method,path))


def test_feature_off_even_for_admin_and_individual_grants(client,db):
    db.get(User,2).role='admin';db.commit();csrf=sign_in(client,'manager@test.local')
    assert client.get('/time-off').status_code==403
    db.add(TimeOffSettings(id=1,enabled=True,everyone=False));db.commit()
    assert client.get('/time-off').status_code==200
    assert 'data-time-off-form' not in client.get('/time-off').text
    db.get(User,2).time_off_access=True;db.commit()
    assert client.get('/time-off').status_code==200
    response=client.post('/admin/time-off',data={'csrf':csrf,'enabled':'on','everyone':'on'})
    assert response.status_code==200
    sign_in(client)
    assert client.get('/time-off').status_code==200
    assert 'href="/time-off"' in client.get('/').text
    db.get(TimeOffSettings,1).enabled=False;db.commit()
    assert client.get('/time-off').status_code==403


@pytest.mark.parametrize('days,reason,status',[(13,'Appointment',422),(14,'',422),(14,'Appointment',303)])
def test_notice_reason_and_full_days(client,db,pilot,days,reason,status):
    csrf=sign_in(client);payload=data(csrf,days);payload['reason']=reason
    assert client.post('/time-off',data=payload,follow_redirects=False).status_code==status


def test_partial_day_validation_and_optional_decline_reason(client,db,pilot):
    csrf=sign_in(client);payload=data(csrf);payload.pop('full_day');payload.update({'from':'09:00','to':'08:00'})
    assert client.post('/time-off',data=payload).status_code==422
    payload['to']='12:00'
    assert client.post('/time-off',data=payload).status_code==200
    change=db.scalar(select(Change))
    assert not change.proposed['full_day']
    csrf=sign_in(client,'manager@test.local')
    assert client.post(f'/time-off/{change.id}/decision',data={'csrf':csrf,'decision':'reject'}).status_code==200
    assert db.get(Change,change.id).status=='rejected'


def test_scoping_duplicates_and_no_generic_decision_bypass(client,db,pilot):
    change=request(client,db)
    csrf=sign_in(client)
    assert client.post('/time-off',data=data(csrf)).status_code==409
    assert client.post(f'/time-off/{change.id}/decision',data={'csrf':csrf,'decision':'approve'}).status_code==403
    db.get(User,3).time_off_access=True;db.commit();csrf=sign_in(client,'other@test.local')
    assert client.get(f'/time-off/{change.id}').status_code==404
    assert client.post(f'/time-off/{change.id}/decision',data={'csrf':csrf,'decision':'approve'}).status_code==403
    csrf=sign_in(client,'manager@test.local')
    assert client.post(f'/requests/{change.id}/decision',data={'csrf':csrf,'decision':'reject','note':'test'}).status_code==404


def test_blackout_blocks_submission_and_counts_normal_availability(client,db,pilot,monkeypatch):
    api=API();row=blackout(db,1)
    zone=ZoneInfo(settings().business_timezone);a=datetime.combine(row.day,time(5),zone)
    api.events[2]=[{'type':1,'start_time':a.isoformat(),'end_time':a.replace(hour=23).isoformat(),'all_day':False}]
    monkeypatch.setattr('app.time_off.WIW',lambda:api)
    csrf=sign_in(client)
    response=client.post('/time-off',data=data(csrf))
    assert response.status_code==200
    from app.time_off_submission import process_submission
    process_submission(sessionmaker(db.bind,expire_on_commit=False),lambda:api)
    db.expire_all()
    saved=db.scalar(select(Change).where(Change.action=='time_off'))
    assert saved.status=='submission_blocked'
    assert 'Holiday staffing' in client.get(f'/time-off/{saved.id}').text
    payload=data(csrf);payload.pop('full_day');payload.update({'from':'12:00','to':'17:00'})
    assert client.post('/time-off',data=payload).status_code==200
    employee_page=client.get(f'/time-off?check_date={row.day}').text
    assert 'Check date' not in employee_page and '<h2>Blackout dates</h2>' not in employee_page


def test_blackout_permission_and_zero_capacity(client,db,pilot):
    csrf=sign_in(client,'manager@test.local')
    payload={'csrf':csrf,'location':'South','day':(local_today()+timedelta(days=20)).isoformat(),
             'period':'all_day','maximum':'0','explanation':'High volume','evening_end':'22'}
    assert client.post('/time-off/blackouts',data=payload).status_code==403
    payload['location']='North'
    assert client.post('/time-off/blackouts',data=payload).status_code==200
    assert db.scalar(select(Blackout)).evening_end==(23 if (local_today()+timedelta(days=20)).weekday() in (4,5) else 22)
    csrf=sign_in(client)
    assert client.post('/time-off',data=data(csrf)).status_code==409


@pytest.mark.parametrize('failure',[None,'post','verify','readback','wrong_id'])
def test_durable_wiw_creation_and_no_replay(client,db,pilot,monkeypatch,failure):
    monkeypatch.setattr(settings(),'dry_run',False);monkeypatch.setattr(settings(),'wiw_mode','live')
    change=request(client,db);csrf=sign_in(client,'manager@test.local')
    assert client.post(f'/time-off/{change.id}/decision',data={'csrf':csrf,'decision':'approve'}).status_code==200
    assert change.status=='queued'
    class Broken(API):
        def call(self,method,path,**kwargs):
            if method=='POST' and failure=='post': raise WIWError('Uncertain write')
            result=super().call(method,path,**kwargs)
            if method=='POST' and failure=='verify': result['request']['user_id']=999
            if path=='/2/requests/99' and failure=='wrong_id': result['request']['id']=100
            if path=='/2/requests/99' and failure=='readback': raise WIWError('Read unavailable')
            return result
    api=Broken();factory=sessionmaker(db.bind,expire_on_commit=False)
    assert process_time_off(factory,lambda:api)==1
    db.expire_all();assert db.get(Change,change.id).status==('applied' if failure is None else 'needs_reconciliation')
    assert process_time_off(factory,lambda:api)==0
    assert len(api.writes)<=1
    if failure is None:
        assert api.writes[0]['paid'] is False and api.writes[0]['user_status']==2
        assert api.writes[0]['end_time'].split('T')[1].startswith('23:59:59')


def test_capacity_reservation_stops_second_approval(client,db,pilot,monkeypatch):
    first=request(client,db)
    # Second employee at the same primary stand, not a secondary-stand employee.
    db.get(User,3).role='employee'
    db.get(User,3).location='North';db.get(User,3).time_off_access=True;db.commit()
    csrf=sign_in(client,'other@test.local');assert client.post('/time-off',data=data(csrf)).status_code==200
    second=db.scalar(select(Change).where(Change.employee_id==3))
    blackout(db,1);monkeypatch.setattr('app.time_off.WIW',API)
    csrf=sign_in(client,'manager@test.local')
    assert client.post(f'/time-off/{first.id}/decision',data={'csrf':csrf,'decision':'approve'}).status_code==200
    assert client.post(f'/time-off/{second.id}/decision',data={'csrf':csrf,'decision':'approve'}).status_code==409
    assert db.get(Change,second.id).status=='pending'


def test_feature_off_pauses_queued_work(client,db,pilot):
    change=request(client,db);csrf=sign_in(client,'manager@test.local')
    client.post(f'/time-off/{change.id}/decision',data={'csrf':csrf,'decision':'approve'})
    db.get(TimeOffSettings,1).enabled=False;db.commit()
    assert process_time_off(sessionmaker(db.bind),API)==0
    assert change.status=='queued'


def test_distinct_people_primary_stand_and_period_boundaries(client,db,pilot,monkeypatch):
    from app.time_off import blocked_people
    from app.time_off_wiw import read_requests
    monkeypatch.setattr(settings(),'wiw_mode','live')
    row=blackout(db,2);api=API()
    day=datetime.combine(row.day,time(),ZoneInfo(settings().business_timezone))
    # Same employee unavailable and approved off counts once. Secondary stand does not count.
    db.get(User,3).secondary_location='North';db.commit()
    api.events[1]=[{'type':1,'start_time':day.replace(hour=5).isoformat(),
        'end_time':day.replace(hour=6).isoformat()}]
    api.external=[{'id':id,'account_id':settings().wiw_account_id,'user_id':uid,'user_status':2,
        'start_time':day.replace(hour=5).isoformat(),'end_time':day.replace(hour=12).isoformat()}
        for id,uid in [(41,1),(42,3)]]
    people,_,_=blocked_people(db,api,row,read_requests(api,row.day,row.day),{})
    assert people=={1}
    row.period='afternoon'
    assert blocked_people(db,api,row,api.external,{})[0]==set()
    row.period='evening';row.evening_end=22
    api.events[1]=[{'type':1,'start_time':day.replace(hour=22).isoformat(),
        'end_time':day.replace(hour=23).isoformat()}]
    expected=set()  # An hour unavailable never consumes a whole-day spot.
    assert blocked_people(db,api,row,[],{})[0]==expected
    row.evening_end=23  # Older stored overrides cannot change the weekday rule.
    assert blocked_people(db,api,row,[],{})[0]==expected


def test_dry_run_has_no_write_and_time_off_does_not_use_availability_quota(client,db,pilot):
    from app.request_limits import request_usage
    change=request(client,db);csrf=sign_in(client,'manager@test.local')
    assert request_usage(db,1)['count']==0
    client.post(f'/time-off/{change.id}/decision',data={'csrf':csrf,'decision':'approve'})
    api=API();process_time_off(sessionmaker(db.bind),lambda:api)
    db.expire_all()
    assert db.get(Change,change.id).status=='approved_dry_run'
    assert not api.writes


def test_multi_day_display_and_dst_duration():
    from app.time_off import parse_form,interval
    from app.presentation import time_off_label
    from datetime import timezone
    # Dates are generated for the next fall transition, always >=14 days away.
    year=local_today().year+1
    from datetime import date
    day=date(year,11,1)
    day+=timedelta(days=(6-day.weekday())%7)
    proposed,_=parse_form({'first':str(day),'full_day':'on','reason':'Trip'})
    a,b=interval(proposed)
    assert (b.astimezone(timezone.utc)-a.astimezone(timezone.utc)).total_seconds()==25*3600
    assert 'All day' in time_off_label(proposed)
    assert '12:00' not in time_off_label(proposed)


def test_incomplete_wiw_time_off_fails_closed(monkeypatch):
    from app.time_off_wiw import read_requests
    monkeypatch.setattr(settings(),'wiw_mode','live')
    class Repeated(API):
        def call(self,*args,**kwargs):
            return {'requests':[{'id':1,'user_id':1,'account_id':settings().wiw_account_id}], 'more':True}
    with pytest.raises(WIWError,match='pagination'):
        read_requests(Repeated(),local_today(),local_today())


def test_two_postgres_workers_do_not_repeat_time_off(client,db,pilot,monkeypatch):
    if db.bind.dialect.name!='postgresql': pytest.skip('Requires PostgreSQL row locking')
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    monkeypatch.setattr(settings(),'dry_run',False);monkeypatch.setattr(settings(),'wiw_mode','live')
    change=request(client,db);csrf=sign_in(client,'manager@test.local')
    client.post(f'/time-off/{change.id}/decision',data={'csrf':csrf,'decision':'approve'})
    db.commit()
    entered,release=Event(),Event()
    class Slow(API):
        def call(self,method,path,**kwargs):
            if method=='POST':
                entered.set();assert release.wait(10)
            return super().call(method,path,**kwargs)
    api=Slow();factory=sessionmaker(db.bind,expire_on_commit=False)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first=pool.submit(process_time_off,factory,lambda:api)
        assert entered.wait(10)
        try: assert pool.submit(process_time_off,factory,lambda:api).result(5)==0
        finally: release.set()
        assert first.result(10)==1
    assert len(api.writes)==1


def test_unrelated_period_does_not_require_wiw_capacity_read(client,db,pilot,monkeypatch):
    blackout(db,0,period='morning')
    class Unreachable(API):
        def read(self,*args): raise AssertionError('Unrelated period must not read WIW')
        def call(self,*args,**kwargs): raise AssertionError('Unrelated period must not read WIW')
    monkeypatch.setattr('app.time_off.WIW',Unreachable)
    monkeypatch.setattr(settings(),'wiw_mode','live')
    csrf=sign_in(client);payload=data(csrf);payload.pop('full_day')
    payload.update({'from':'12:00','to':'17:00'})
    assert client.post('/time-off',data=payload).status_code==200


def test_blackout_never_blocks_normal_availability_changes(client,db,pilot):
    from test_portal import submit,Fake
    from app.workflow import decide
    day=local_today()+timedelta(days=30)
    for period in ('morning','afternoon','evening'):
        db.add(Blackout(location='North',day=day,period=period,maximum=0,
                       explanation='Full capacity',evening_end=23))
    db.commit()
    submit(client)
    change=db.scalar(select(Change).where(Change.action=='weekly'))
    decide(db,db.get(User,2),change.id,'approve','',Fake())
    assert change.status=='approved_dry_run'


def test_notification_button_uses_saved_request_not_comment(client,db,pilot,monkeypatch):
    from app.mailer import process_batch
    monkeypatch.setattr(settings(),'email_enabled',True)
    db.get(User,1).notification_email='employee@example.com'
    db.get(User,2).notification_email='manager@example.com';db.commit()
    change=request(client,db)
    item=db.scalar(select(EmailOutbox))
    item.body='View request: https://example.invalid/untrusted\n'+item.body;db.commit()
    links=[]
    assert process_batch(sessionmaker(db.bind),lambda message: links.append(message.link))==1
    assert links==[settings().public_base_url.rstrip('/')+f'/time-off/{change.id}']


@pytest.mark.parametrize('weekday',range(7))
@pytest.mark.parametrize('period',['all_day','evening'])
def test_blackout_closing_follows_day_of_week(weekday,period):
    from app.time_off import blackout_interval,blackout_label
    from datetime import date
    day=date(2026,11,2)+timedelta(days=weekday)
    row=Blackout(day=day,period=period,evening_end=22)
    start,end=blackout_interval(row)
    expected=23 if weekday in (4,5) else 22
    assert start.hour==(5 if period=='all_day' else 17)
    assert end.hour==expected
    assert f'{expected-12} PM' in blackout_label(row)


def test_blackout_defaults_to_whole_day_and_counts_each_person_once(client,db,pilot,monkeypatch):
    csrf=sign_in(client,'manager@test.local');day=local_today()+timedelta(days=20)
    payload={'csrf':csrf,'location':'North','day':str(day),'maximum':'1','explanation':'Holiday'}
    assert client.post('/time-off/blackouts',data=payload).status_code==200
    row=db.scalar(select(Blackout))
    assert row.period=='all_day'
    api=API();zone=ZoneInfo(settings().business_timezone);start=datetime.combine(day,time(5),zone)
    api.events[2]=[{'type':1,'start_time':start.replace(hour=hour).isoformat(),
                   'end_time':start.replace(hour=finish).isoformat()} for hour,finish in ((5,12),(12,23))]
    monkeypatch.setattr('app.time_off.WIW',lambda:api)
    csrf=sign_in(client);partial=data(csrf);partial.pop('full_day')
    partial.update({'from':'12:00','to':'13:00'})
    assert client.post('/time-off',data=partial).status_code==200
    from app.time_off_submission import process_submission
    process_submission(sessionmaker(db.bind,expire_on_commit=False),lambda:api)
    db.expire_all()
    assert db.scalar(select(Change).where(Change.action=='time_off')).status=='submission_blocked'
    coverage=capacity(db,api,db.get(User,1),{'start':start.isoformat(),'end':start.replace(hour=22).isoformat()})
    assert coverage[0]['count']==1


def test_managers_only_manage_scoped_stands_and_cannot_select_all(client,db,pilot):
    csrf=sign_in(client,'manager@test.local')
    html=client.get('/time-off').text
    assert 'value="North" readonly' in html
    assert 'name="all_stands"' not in html and '<option>South</option>' not in html
    payload={'csrf':csrf,'day':str(local_today()+timedelta(days=20)),'maximum':'2','explanation':'Holiday'}
    assert client.post('/time-off/blackouts',data={**payload,'all_stands':'on'}).status_code==403
    assert client.post('/time-off/blackouts',data={**payload,'location':'South'}).status_code==403
    assert db.scalar(select(Blackout)) is None


def test_admin_can_apply_blackout_to_specific_or_all_stands(client,db,pilot):
    from app.models import Location
    db.get(User,2).role='admin'
    db.add(Location(name='West'));db.commit()
    csrf=sign_in(client,'manager@test.local')
    html=client.get('/time-off').text
    assert 'name="all_stands"' in html and 'value="West"' in html
    payload={'csrf':csrf,'day':str(local_today()+timedelta(days=20)),'maximum':'2','explanation':'Holiday',
             'locations':['South','West']}
    assert client.post('/time-off/blackouts',data=payload).status_code==200
    assert set(db.scalars(select(Blackout.location)))=={'South','West'}
    assert client.post('/time-off/blackouts',data={**payload,'locations':['West','Unknown']}).status_code==403
    assert set(db.scalars(select(Blackout.location)))=={'South','West'}
    payload['all_stands']='on';payload['maximum']='3'
    assert client.post('/time-off/blackouts',data=payload).status_code==200
    rows=db.scalars(select(Blackout)).all()
    assert {row.location for row in rows}=={'North','South','West'}
    assert all(row.maximum==3 for row in rows)


def test_blackout_list_counts_requests_approved_and_caps_by_stand_and_period(client,db,pilot):
    from app.time_off import blackout_request_counts
    morning=blackout(db,3,'morning');evening=blackout(db,2,'evening')
    start=datetime.combine(morning.day,time(8),ZoneInfo(settings().business_timezone))
    def add(uid,status,start,end):
        change=Change(employee_id=uid,location=db.get(User,uid).location,wiw_user_id=uid,action='time_off',
                      proposed={'start':start.isoformat(),'end':end.isoformat(),'full_day':False},
                      status=status,before={},read_start=start.isoformat(),read_end=end.isoformat())
        db.add(change);db.flush();return change
    add(1,'pending',start,start.replace(hour=9))
    add(1,'queued',start,start.replace(hour=10))
    add(1,'rejected',start,start.replace(hour=11))
    add(1,'applied',start.replace(hour=17),start.replace(hour=18))
    add(3,'applied',start,start.replace(hour=9))  # Other primary stand.
    archived=add(1,'applied',start,start.replace(hour=9))
    db.add(Audit(change_id=archived.id,actor_id=2,event='employee_archived',details={}))
    db.commit()
    counts=blackout_request_counts(db,[morning,evening])
    assert counts[morning.id]=={'requests':3,'approved':1}
    assert counts[evening.id]=={'requests':1,'approved':1}
    sign_in(client,'manager@test.local')
    html=client.get('/time-off').text
    assert '<dt>Requests</dt><dd>3</dd>' in html
    assert '<dt>Approved</dt><dd>1</dd>' in html
    assert '<dt>Cap</dt><dd>3</dd>' in html
    assert 'Check date' not in html
    sign_in(client)
    html=client.get('/time-off?check_date=invalid').text
    assert '<h2>Blackout dates</h2>' not in html
    assert '<dt>Requests</dt>' not in html


def test_manager_blackouts_without_personal_time_off_access(client,db,pilot):
    db.get(User,2).time_off_access=False;db.commit()
    csrf=sign_in(client,'manager@test.local')
    assert 'href="/time-off"' in client.get('/').text
    html=client.get('/time-off').text
    assert 'Create blackout date' in html and 'data-time-off-form' not in html
    assert html.index('Create blackout date') < html.index('<summary>Blackout dates</summary>')
    payload={'csrf':csrf,'location':'North','day':str(local_today()+timedelta(days=20)),
             'maximum':'2','explanation':'Holiday'}
    assert client.post('/time-off/blackouts',data=payload).status_code==200
    row=db.scalar(select(Blackout));assert row.maximum==2
    assert 'Holiday' in client.get('/time-off').text
    assert client.post('/time-off/blackouts',data={**payload,'maximum':'3'}).status_code==200
    db.refresh(row);assert row.maximum==3
    assert client.post('/time-off/blackouts',data={**payload,'location':'South'}).status_code==403
    assert client.post('/time-off',data=data(csrf)).status_code==403
    assert client.post('/time-off/blackouts',data={**payload,'remove':'yes'}).status_code==200
    assert db.scalar(select(Blackout)) is None
    db.get(TimeOffSettings,1).enabled=False;db.commit()
    assert client.get('/time-off').status_code==403
    assert client.post('/time-off/blackouts',data=payload).status_code==403


def test_employee_cannot_manage_blackouts(client,db,pilot):
    csrf=sign_in(client)
    assert 'Manage blackout dates' not in client.get('/time-off').text
    assert client.post('/time-off/blackouts',data={'csrf':csrf,'location':'North',
        'day':str(local_today()+timedelta(days=20)),'maximum':'2','explanation':'Holiday'}).status_code==403


def test_all_stand_manager_can_bulk_manage_blackouts(client,db,pilot):
    from app.models import Scope, Location
    from app.locations import location_choices
    manager=db.get(User,2)
    existing=set(db.scalars(select(Scope.location).where(Scope.manager_id==manager.id)))
    for location in location_choices(db):
        if location and location not in existing:
            db.add(Scope(manager_id=manager.id,location=location))
    db.commit()
    csrf=sign_in(client,'manager@test.local')
    assert 'name="all_stands"' in client.get('/time-off').text
    payload={'csrf':csrf,'day':str(local_today()+timedelta(days=20)),
             'maximum':'2','explanation':'Holiday','all_stands':'on'}
    assert client.post('/time-off/blackouts',data=payload).status_code==200
    assert set(db.scalars(select(Blackout.location)))==set(location_choices(db))
    assert client.post('/time-off/blackouts',data={**payload,'maximum':'4'}).status_code==200
    assert all(row.maximum==4 for row in db.scalars(select(Blackout)))
    assert client.post('/time-off/blackouts',data={**payload,'remove':'yes'}).status_code==200
    assert db.scalar(select(Blackout)) is None
    assert db.get(User,2).role=='manager'
    db.add(Location(name='New stand'));db.commit()
    assert 'name="all_stands"' not in client.get('/time-off').text
    assert client.post('/time-off/blackouts',data=payload).status_code==403


def test_manager_edits_and_deletes_existing_blackout(client,db,pilot):
    from app.models import AdminAudit
    row=blackout(db,2)
    ident=row.id
    db.get(User,2).time_off_access=False;db.commit()
    token=sign_in(client,'manager@test.local')
    html=client.get('/time-off').text
    assert f'action="/time-off/blackouts/{ident}"' in html
    assert 'Edit blackout' in html and 'Delete blackout' in html
    day=local_today()+timedelta(days=25)
    payload={'csrf':token,'action':'edit','day':str(day),
             'maximum':'4','explanation':'Busy evening'}
    assert client.post(f'/time-off/blackouts/{ident}',data=payload).status_code==200
    db.refresh(row)
    assert (row.day,row.period,row.maximum,row.explanation)==(day,'all_day',4,'Busy evening')
    assert row.evening_end==(23 if day.weekday() in (4,5) else 22)
    assert db.scalar(select(AdminAudit).where(AdminAudit.target_id==2)).details['before']['maximum']==2
    assert client.post(f'/time-off/blackouts/{ident}',data={'csrf':token,'action':'delete'}).status_code==200
    db.expire_all();assert db.get(Blackout,ident) is None


@pytest.mark.parametrize('action',['edit','delete'])
def test_blackout_mutations_reject_other_stands_and_employees(client,db,pilot,action):
    row=blackout(db);row.location='South';db.commit()
    token=sign_in(client,'manager@test.local')
    payload={'csrf':token,'action':action,'day':str(row.day),'period':'all_day',
             'maximum':'0','explanation':'Changed'}
    assert client.post(f'/time-off/blackouts/{row.id}',data=payload).status_code==403
    row.location='North';db.commit()
    token=sign_in(client)
    assert client.post(f'/time-off/blackouts/{row.id}',data={**payload,'csrf':token}).status_code==403
    db.refresh(row);assert row.maximum==1


def test_blackout_edit_rejects_duplicate_invalid_and_disabled(client,db,pilot):
    row=blackout(db);other=blackout(db,3,'all_day')
    token=sign_in(client,'manager@test.local')
    payload={'csrf':token,'action':'edit','day':str(row.day),'period':'all_day',
             'maximum':'2','explanation':'Holiday'}
    url=f'/time-off/blackouts/{row.id}'
    assert client.post(url,data=payload).status_code==409
    assert client.post(url,data={**payload,'period':'invalid'}).status_code==422
    assert client.post(url,data={**payload,'maximum':'-1'}).status_code==422
    assert client.post(url,data={**payload,'csrf':'wrong'}).status_code==403
    db.get(TimeOffSettings,1).enabled=False;db.commit()
    assert client.post(url,data={'csrf':token,'action':'delete'}).status_code==403
    db.refresh(row);assert row.maximum==1 and row.period=='morning'


def test_admin_edits_blackout_outside_approval_scope(client,db,pilot):
    row=blackout(db);row.location='South';db.get(User,2).role='admin';db.commit()
    token=sign_in(client,'manager@test.local')
    assert client.post(f'/time-off/blackouts/{row.id}',data={'csrf':token,'action':'edit',
        'day':str(row.day),'period':'all_day','maximum':'5','explanation':'Updated'}).status_code==200
    db.refresh(row);assert row.maximum==5


@pytest.mark.parametrize('period',['morning','afternoon','evening'])
def test_blackout_forms_and_routes_only_allow_whole_days(client,db,pilot,period):
    row=blackout(db,2,'all_day')
    token=sign_in(client,'manager@test.local')
    html=client.get('/time-off').text
    assert 'name="period"' not in html and 'name="limit_period"' not in html
    assert 'Limit to a specific period' not in html
    assert 'data-partial-times' in html  # Employee partial-day time off stays supported.
    payload={'csrf':token,'location':'North','day':str(row.day),'period':period,
             'maximum':'3','explanation':'Busy day'}
    assert client.post('/time-off/blackouts',data=payload).status_code==422
    assert client.post(f'/time-off/blackouts/{row.id}',data={**payload,'action':'edit'}).status_code==422
    db.refresh(row);assert row.period=='all_day' and row.maximum==2


def test_capacity_reads_each_employee_once_across_dates(db,pilot):
    row=blackout(db,10,period='all_day')
    db.add(Blackout(location='North',day=row.day+timedelta(days=1),period='all_day',maximum=10,
                   explanation='Holiday',evening_end=23));db.commit()
    class Counting(API):
        def __init__(self): super().__init__();self.reads=[]
        def read(self,uid,start,end):
            self.reads.append((uid,start,end))
            return super().read(uid,start,end)
    api=Counting();zone=ZoneInfo(settings().business_timezone)
    a=datetime.combine(row.day,time(),zone)
    result=capacity(db,api,db.get(User,1),{'start':a.isoformat(),'end':(a+timedelta(days=2)).isoformat()})
    assert len(result)==2
    assert sorted(x[0] for x in api.reads)==[1,2]


@pytest.mark.parametrize('route,helper', [('submit','submit_checked'),('decision','decision_checked'),('save_blackout','save_blackout_checked'),('edit_blackout','edit_blackout_checked'),('access','access_checked')])
def test_slow_time_off_check_does_not_block_event_loop(monkeypatch,route,helper):
    import asyncio
    import threading
    import app.time_off as module
    entered=threading.Event();release=threading.Event()
    def slow(*args):
        entered.set()
        assert release.wait(2), 'Event loop was blocked by capacity check'
        return 'done'
    monkeypatch.setattr(module,helper,slow)
    class Request:
        async def form(self,**kwargs): return {}
    async def exercise():
        args=(Request(),1,None) if route in ('decision','edit_blackout') else (Request(),None)
        task=asyncio.create_task(getattr(module,route)(*args))
        for _ in range(100):
            if entered.is_set(): break
            await asyncio.sleep(.005)
        assert entered.is_set()
        release.set()
        assert await task=='done'
    asyncio.run(exercise())


def test_capacity_timeout_preserves_request_and_retries(client,db,pilot,monkeypatch):
    from app.time_off_submission import process_submission
    blackout(db,10)
    def unavailable(*args,**kwargs):
        raise WIWError('Checking blackout availability took too long.',reason='timeout')
    original=__import__('app.time_off',fromlist=['check_capacity']).check_capacity
    monkeypatch.setattr('app.time_off.check_capacity',unavailable)
    token=sign_in(client)
    response=client.post('/time-off',data=data(token),follow_redirects=False)
    assert response.status_code==303
    saved=db.scalar(select(Change).where(Change.action=='time_off'))
    assert saved.status=='submission_check'
    assert saved.employee_note=='Appointment'
    assert client.post('/time-off',data=data(token)).status_code==409
    db.rollback()
    factory=sessionmaker(db.bind,expire_on_commit=False)
    assert process_submission(factory,API)==1
    db.refresh(saved);assert saved.status=='submission_check'
    assert process_submission(factory,API)==0  # Backoff, not a busy retry loop.
    saved.before={**saved.before,'submission_next_check':0};db.commit()
    monkeypatch.setattr('app.time_off.check_capacity',original)
    assert process_submission(factory,API)==1
    db.refresh(saved);assert saved.status=='pending'
    assert process_submission(factory,API)==0
    assert len(db.scalars(select(Audit).where(Audit.change_id==saved.id,Audit.event=='submitted')).all())==1


@pytest.mark.parametrize('worker_result',['ok','full','timeout'])
def test_approval_capacity_timeout_defers_to_worker(client,db,pilot,monkeypatch,worker_result):
    change=request(client,db)
    monkeypatch.setattr(settings(),'dry_run',False)
    monkeypatch.setattr(settings(),'wiw_mode','live')
    def timeout(*args,**kwargs):
        raise WIWError('When I Work took too long to respond.',reason='timeout')
    original=__import__('app.time_off',fromlist=['check_capacity']).check_capacity
    monkeypatch.setattr('app.time_off.check_capacity',timeout)
    csrf=sign_in(client,'manager@test.local')
    response=client.post(f'/time-off/{change.id}/decision',data={'csrf':csrf,'decision':'approve'},follow_redirects=False)
    assert response.status_code==303 and response.headers['location']=='/time-off'
    db.refresh(change);assert change.status=='queued'
    assert db.scalar(select(Audit.id).where(Audit.change_id==change.id,Audit.event=='capacity_check_deferred'))
    # Repeated clicks cannot enqueue or write the same approval again.
    client.post(f'/time-off/{change.id}/decision',data={'csrf':csrf,'decision':'approve'})
    assert len(db.scalars(select(Audit).where(Audit.change_id==change.id,Audit.event=='approval_queued')).all())==1
    # The test client reuses this session. A real request closes it, releasing
    # the duplicate-decision row locks before the separate worker runs.
    db.rollback()
    if worker_result!='timeout':
        monkeypatch.setattr('app.time_off.check_capacity',original)
    if worker_result=='full': blackout(db,0)
    api=API()
    assert process_time_off(sessionmaker(db.bind,expire_on_commit=False),lambda:api)==1
    db.refresh(change)
    assert change.status==('applied' if worker_result=='ok' else 'approval_failed')
    assert len(api.writes)==(1 if worker_result=='ok' else 0)


def test_approval_auth_failure_is_not_deferred(client,db,pilot,monkeypatch):
    change=request(client,db)
    def broken(*args,**kwargs): raise WIWError('Connection needs attention',reason='authentication')
    monkeypatch.setattr('app.time_off.check_capacity',broken)
    csrf=sign_in(client,'manager@test.local')
    response=client.post(f'/time-off/{change.id}/decision',data={'csrf':csrf,'decision':'approve'})
    assert response.status_code==503
    db.refresh(change);assert change.status=='pending'


@pytest.mark.parametrize('weekday',[0,4,5,6])
@pytest.mark.parametrize('hours,counts',[((5,12),False),((12,23),False),((5,22),None),((5,23),True),((0,5),False)])
def test_regular_availability_counts_only_full_operating_day(db,pilot,weekday,hours,counts):
    from datetime import date
    from app.time_off import blocked_people
    day=date(2027,5,24)+timedelta(days=weekday)
    row=Blackout(location='North',day=day,period='all_day',maximum=10,explanation='Holiday')
    api=API();start=datetime.combine(day,time(),ZoneInfo(settings().business_timezone))
    api.events[1]=[{'type':1,'start_time':start.replace(hour=hours[0]).isoformat(),
                   'end_time':start.replace(hour=hours[1]).isoformat()}]
    expected=weekday not in (4,5) if counts is None else counts
    assert blocked_people(db,api,row,[],{})[0]==({1} if expected else set())


def test_partial_approved_time_off_still_counts(db,pilot):
    from app.time_off import blocked_people
    row=blackout(db,2,'all_day');api=API()
    start=datetime.combine(row.day,time(9),ZoneInfo(settings().business_timezone))
    external=[{'user_id':1,'status':2,'start_time':start.isoformat(),'end_time':(start+timedelta(hours=1)).isoformat()}]
    assert blocked_people(db,api,row,external,{})[0]=={1}


def test_blackout_usage_by_person(client,db,pilot,monkeypatch):
    from app import blackout_snapshot
    row=blackout(db,1,'all_day')
    start=datetime.combine(row.day,time(9),ZoneInfo(settings().business_timezone))
    end=start+timedelta(hours=1)
    url='/time-off/blackouts/counts?location=North'
    sign_in(client)
    assert client.get(url).status_code==403
    sign_in(client,'other@test.local')
    assert client.get(url).status_code==403
    sign_in(client,'manager@test.local')
    monkeypatch.setattr(blackout_snapshot,'snapshot',lambda *args:None)
    assert client.get(url).status_code==202
    html=client.get('/time-off').text
    metrics=html.split('<dl class="blackout-metrics">')[1].split('</dl>')[0]
    assert f'<dt>People off</dt><dd data-usage="{row.id}"' in metrics
    assert metrics.index('Approved') < metrics.index('People off') < metrics.index('Cap')
    assert 'blackout-usage' not in html
    events={('events',1):[{'type':1,'start_time':start.replace(hour=5).isoformat(),
        'end_time':start.replace(hour=23).isoformat()}],('events',2):[]}
    external=[{'user_id':uid,'status':2,'start_time':start.isoformat(),'end_time':end.isoformat()}
              for uid in (1,1,3)]
    monkeypatch.setattr(blackout_snapshot,'snapshot',lambda *args:(external,events))
    def counts(): return client.get(url).json()[str(row.id)]
    assert counts()==dict(used=1,maximum=1,approved=1,unavailable=1,both=1)
    change=Change(employee_id=2,location='North',wiw_user_id=2,action='time_off',status='pending',
        proposed={'start':start.isoformat(),'end':end.isoformat(),'full_day':False},
        before={},read_start=start.isoformat(),read_end=end.isoformat())
    db.add(change);db.commit()
    assert counts()['used']==1
    change.status='applied';db.commit()
    assert counts()==dict(used=2,maximum=1,approved=2,unavailable=1,both=1)
    def fail(*args): raise WIWError('timeout')
    monkeypatch.setattr(blackout_snapshot,'snapshot',fail)
    assert client.get(url).status_code==503


def test_blackout_display_background_read(client,db,pilot,monkeypatch):
    from app import blackout_snapshot as display
    monkeypatch.setattr(display,'_jobs',{})
    row=blackout(db,4,'all_day')
    sign_in(client,'manager@test.local')
    url='/time-off/blackouts/counts?location=North'
    assert client.get(url).status_code==202
    job=display._jobs['North'][1]
    job.result(timeout=5)
    assert client.get(url).json()[str(row.id)]==dict(used=0,maximum=4,approved=0,unavailable=0,both=0)
    assert display._jobs['North'][1] is job
    db.get(User,1).active=False
    db.commit()
    assert client.get(url).status_code==202
    display._jobs['North'][1].result(timeout=5)


def test_shared_bulk_report_preloads_counts_and_blocks_immediately(client,db,pilot,monkeypatch):
    from app import blackout_snapshot as display
    monkeypatch.setattr(settings(),'wiw_mode','live')
    row=blackout(db,1,'all_day')
    south=Blackout(location='South',day=row.day,period='all_day',maximum=1,explanation='South only')
    db.add(south);db.commit()
    start=datetime.combine(row.day,time(5),ZoneInfo(settings().business_timezone))
    calls=[]
    class Bulk:
        def __init__(self,**kwargs): pass
        def call(self,method,path,params):
            assert method=='GET'
            calls.append(path)
            if path=='/2/requests':
                return {'requests':[], 'more':False}
            assert params['include_all']=='true' and 'user_id' not in params
            return {'availabilityevents':[dict(id=uid,user_id=uid,account_id=settings().wiw_account_id,
                type=1,start_time=start.isoformat(),end_time=start.replace(hour=hour).isoformat())
                for uid,hour in [(2,23),(3,12)]]}
    monkeypatch.setattr(display,'WIW',Bulk)
    factory=sessionmaker(db.bind,expire_on_commit=False)
    display.refresh_reports(factory)
    display.refresh_reports(factory)
    db.expire_all()
    assert calls==['/2/availabilityevents','/2/requests']
    def forbidden(*args): raise AssertionError('Unexpected network lookup')
    monkeypatch.setattr(display,'snapshot',forbidden)
    sign_in(client,'manager@test.local')
    html=client.get('/time-off').text
    assert '>1</dd>' in html.split(f'data-usage="{row.id}"')[1].split('</div>')[0]
    assert client.get('/time-off/blackouts/counts?location=North').json()[str(row.id)]['used']==1
    csrf=sign_in(client)
    html=client.get('/time-off').text
    assert 'blackout limit has been reached' in html and 'Holiday staffing' in html
    assert 'South only' not in html and 'data-usage=' not in html
    for payload in (data(csrf), data(csrf,days=19,last=(row.day+timedelta(days=1)).isoformat())):
        response=client.post('/time-off',data=payload)
        assert response.status_code==409 and 'blackout limit has been reached' in response.text
    assert db.scalar(select(Change.id)) is None
    assert calls==['/2/availabilityevents','/2/requests']
    row.maximum=2;db.commit()
    assert client.post('/time-off',data=data(csrf),follow_redirects=False).status_code==303


def test_local_approval_fills_cap_even_before_first_report(client,db,pilot):
    row=blackout(db,1,'all_day')
    start=datetime.combine(row.day,time(10),ZoneInfo(settings().business_timezone))
    end=start+timedelta(hours=1)
    change=Change(employee_id=2,location='North',wiw_user_id=2,action='time_off',status='queued',
        proposed={'start':start.isoformat(),'end':end.isoformat(),'full_day':False},
        before={},read_start=start.isoformat(),read_end=end.isoformat())
    db.add(change);db.commit()
    token=sign_in(client)
    assert client.post('/time-off',data=data(token)).status_code==409
    change.before={'wiw_decision':4};db.commit()
    assert client.post('/time-off',data=data(token),follow_redirects=False).status_code==303


def test_new_blackout_uses_latest_approved_availability_before_report(client,db,pilot):
    from app.models import WeeklySchedule
    row=blackout(db,1,'all_day')
    def schedule(mode):
        change=Change(employee_id=2,wiw_user_id=2,location='North',action='weekly',status='applied',
            proposed={},before={},read_start='',read_end='')
        db.add(change);db.flush()
        db.add(WeeklySchedule(employee_id=2,change_id=change.id,effective_date=row.day,
            days=[dict(mode=mode)]*7,dry_run=settings().dry_run))
        db.commit()
    schedule('none')
    token=sign_in(client)
    assert client.post('/time-off',data=data(token)).status_code==409
    schedule('all_day')
    assert client.post('/time-off',data=data(token),follow_redirects=False).status_code==303


def test_blackouts_drop_from_list_and_counts_after_local_midnight(client,db,pilot,monkeypatch):
    today=local_today()
    row=Blackout(location='North',day=today,period='all_day',maximum=0,explanation='Today only')
    db.add(row);db.commit()
    sign_in(client,'manager@test.local')
    assert 'Today only' in client.get('/time-off').text
    monkeypatch.setattr('app.time_off.local_today',lambda:today+timedelta(days=1))
    assert 'Today only' not in client.get('/time-off').text
    assert client.get('/time-off/blackouts/counts?location=North').json()=={}
    assert db.get(Blackout,row.id) is not None


def test_long_range_returns_ready_counts_while_worker_populates_later_dates(client,db,pilot,monkeypatch):
    from app import blackout_snapshot as display
    row=blackout(db,4,'all_day')
    display.refresh_reports(sessionmaker(db.bind,expire_on_commit=False))
    for days in (30,90):
        db.add(Blackout(location='North',day=row.day+timedelta(days=days),period='all_day',
                       maximum=1,explanation='Later'))
    db.commit()
    def forbidden(*args): raise AssertionError('Duplicate bulk lookup')
    monkeypatch.setattr(display,'snapshot',forbidden)
    sign_in(client,'manager@test.local')
    response=client.get('/time-off/blackouts/counts?location=North')
    assert response.status_code==202
    assert list(response.json())==[str(row.id)]
    assert response.json()[str(row.id)]['used']==0
