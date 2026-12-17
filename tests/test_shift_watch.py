from copy import deepcopy
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from app import shift_watch as watch
from app.models import ShiftWatchState, ShiftWatchAlert
from app.wiw import WIWError

T=datetime(2026,11,27,17,tzinfo=timezone.utc)
USERS={'1':{'id':1,'name':'Supervisor One','role':5},
       '2':{'id':2,'name':'Employee Two','role':3},
       '3':{'id':3,'name':'Jason DeSchon','role':3},
       '4':{'id':4,'name':'Manager Four','role':2},
       '5':{'id':5,'name':'Admin Five','role':1}}

@pytest.fixture(autouse=True)
def cfg(monkeypatch):
    value=SimpleNamespace(shift_watch_enabled=True,shift_watch_send_enabled=False,
        shift_watch_future_days=365,wiw_account_id=10,wiw_mode='live',email_enabled=True)
    monkeypatch.setattr(watch,'settings',lambda:value)
    monkeypatch.setattr(watch,'WATCHED_IDS',frozenset({1,3,4,5}))
    return value


def shift(uid=1,published=True,**overrides):
    result=dict(id=7,account_id=10,user_id=uid,published=published,
        start_time='2026-12-01T10:00:00-05:00',end_time='2026-12-01T18:00:00-05:00',
        updated_at=(T-timedelta(hours=8)).isoformat(),location_id=11,notes='Original')
    result.update(overrides)
    return result


def event(kind='time_changed',hours=-1,**attrs):
    return {'type':kind,'attributes':dict(at=(T+timedelta(hours=hours)).isoformat(),
                                         actor='Someone Else',**attrs)}


class FakeSource:
    def __init__(self,rows=None,history=None,deleted=(),swaps=None):
        self.rows=rows if rows is not None else {'7':shift()}
        self.events=history or []
        self.deleted=set(deleted)
        self.requests=swaps or {}
        self.history_records={}
    def roster(self): return deepcopy(USERS),3
    def shifts(self,start,end): return deepcopy(self.rows),self.deleted
    def swaps(self): return self.requests,self.rows
    def history(self,ident): return self.events


def previous(row=None):
    return {'watch_version':2,'shifts':{'7':row or shift()},'checked_at':(T-timedelta(hours=6)).isoformat()}


@pytest.mark.parametrize('uid,expected',[(1,1),(2,0),(3,1),(4,1),(5,1)])
def test_any_actor_role_and_jason(uid,expected):
    original=shift(uid)
    changed=shift(uid,notes='Changed',updated_at=(T-timedelta(hours=1)).isoformat())
    _,alerts=watch.collect(FakeSource({'7':changed},[event()]),previous(original),T)
    assert len(alerts)==expected
    if expected: assert 'Someone Else' in alerts[0][2]
    assert watch.RECIPIENTS==('brayden@rva7brew.com','brenda@rva7brew.com')


def test_unpublished_employee_and_initial_publish_are_quiet():
    for original,current,history in [
        (shift(published=False),shift(published=False,notes='New'),[event()]),
        (shift(published=False),shift(published=True),[event('published')]),
    ]:
        _,alerts=watch.collect(FakeSource({'7':current},history),previous(original),T)
        assert alerts==[]


def test_baseline_is_quiet():
    snapshot,alerts=watch.collect(FakeSource(),{},T)
    assert snapshot['shifts'] and alerts==[]


def test_delete_and_unpublish_and_reassignment():
    for rows,history,deleted in [({},[event('deleted')],[7]),
        ({'7':shift(published=False)},[event('unpublished')],[]),
        ({'7':shift(2)},[event('reassigned',user='Employee Two')],[])]:
        _,alerts=watch.collect(FakeSource(rows,history,deleted),previous(),T)
        assert len(alerts)==1


def test_reverted_change_uses_history():
    current=shift(updated_at=(T-timedelta(minutes=30)).isoformat())
    _,alerts=watch.collect(FakeSource({'7':current},[event(),event(hours=-.5)]),previous(),T)
    assert len(alerts)==1
    assert alerts[0][2].count('time changed:')==2


def test_shift_changed_during_scan_is_retried_without_losing_history():
    before=shift()
    after=shift(notes='Changed',updated_at=(T+timedelta(minutes=1)).isoformat())
    history=[event(hours=-1),event(hours=1)]
    snapshot,alerts=watch.collect(FakeSource({'7':after},history),previous(before),T)
    assert not alerts
    assert snapshot['shifts']['7']==before
    assert snapshot['deferred_since']['7']==previous(before)['checked_at']
    later=T+timedelta(hours=2)
    snapshot,alerts=watch.collect(FakeSource({'7':after},history),snapshot,later)
    assert len(alerts)==1
    assert alerts[0][2].count('time time')==0
    assert alerts[0][2].count('time changed:')==2
    assert not snapshot['deferred_since']


def test_new_shift_created_published_then_edited_between_checks():
    history=[event('created',hours=-4,user='Jason DeSchon'),event('published',hours=-3),event()]
    _,alerts=watch.collect(FakeSource({'7':shift(3)},history),
        {'watch_version':2,'shifts':{},'checked_at':(T-timedelta(hours=6)).isoformat()},T)
    assert len(alerts)==1


def test_deleted_shift_without_details_reports_available_history():
    history=[event('created',hours=-4,user='Supervisor One'),event('published',hours=-3),event('deleted')]
    _, alerts=watch.collect(FakeSource({},history,[7]),
        {'watch_version':2,'shifts':{},'checked_at':(T-timedelta(hours=6)).isoformat()},T)
    assert len(alerts)==1
    assert 'details are unavailable' in alerts[0][2]
    assert 'deleted:' in alerts[0][2]


@pytest.mark.parametrize('kind',[1,2])
@pytest.mark.parametrize('status',[0,3,4])
def test_drop_swap_at_creation_even_completed_or_canceled(kind,status):
    req={'id':99,'type':kind,'shift_id':7,'creator_id':2,'status':status,
         'created_at':(T-timedelta(hours=1)).isoformat()}
    _,alerts=watch.collect(FakeSource({'7':shift(3)},swaps={'99':req}),previous(shift(3)),T)
    assert not alerts


def test_new_shift_request_reconstructs_older_history():
    history=[event('created',hours=-24,user='Supervisor One'),event('published',hours=-23)]
    req={'id':99,'type':2,'shift_id':7,'creator_id':2,'created_at':(T-timedelta(hours=1)).isoformat()}
    _,alerts=watch.collect(FakeSource(history=history,swaps={'99':req}),
        {'watch_version':2,'shifts':{},'checked_at':(T-timedelta(hours=6)).isoformat()},T)
    assert not alerts


@pytest.mark.parametrize('stamp,expected',[
    ('2026-03-08T05:00:00+00:00','2026-03-08T00'),
    ('2026-03-08T10:00:00+00:00','2026-03-08T06'),
    ('2026-11-01T04:00:00+00:00','2026-11-01T00'),
    ('2026-11-01T06:30:00+00:00','2026-11-01T00'),
    ('2026-11-01T11:00:00+00:00','2026-11-01T06'),
    ('2026-11-27T17:00:00+00:00','2026-11-27T12'),
    ('2026-11-27T23:00:00+00:00','2026-11-27T18')])
def test_new_york_slots(stamp,expected): assert watch.slot(stamp)==expected


def test_durable_baseline_duplicate_prevention_and_two_recipients(db):
    factory=sessionmaker(db.get_bind(),expire_on_commit=False)
    assert watch.check_once(factory,FakeSource(),T-timedelta(hours=6))=='baseline'
    source=FakeSource({'7':shift(notes='Changed')},[event()])
    assert watch.check_once(factory,source,T)=='checked:1'
    assert watch.check_once(factory,source,T)=='not_due'
    assert watch.check_once(factory,source,T,force=True)=='checked:0'
    with factory() as session:
        rows=session.scalars(select(ShiftWatchAlert)).all()
        assert {r.recipient for r in rows}==set(watch.RECIPIENTS)
        assert len(rows)==2


def test_failed_scan_keeps_cursor_and_retries_later(db):
    factory=sessionmaker(db.get_bind(),expire_on_commit=False)
    watch.check_once(factory,FakeSource(),T-timedelta(hours=6))
    class Broken(FakeSource):
        def shifts(self,*args): raise RuntimeError('private upstream response')
    assert watch.check_once(factory,Broken(),T)=='failed'
    assert watch.check_once(factory,FakeSource(),T+timedelta(minutes=5))=='not_due'
    with factory() as session:
        state=session.get(ShiftWatchState,10)
        assert watch.utc(state.checked_at)==T-timedelta(hours=6)
        assert state.last_error=='RuntimeError'
        assert not session.scalars(select(ShiftWatchAlert)).all()
    assert watch.check_once(factory,FakeSource(),T+timedelta(minutes=16))=='checked:0'


def test_send_switch_recipient_guard_and_ambiguous_failure(db,cfg):
    factory=sessionmaker(db.get_bind(),expire_on_commit=False)
    with factory() as session:
        for recipient in (*watch.RECIPIENTS,'jason@example.com'):
            session.add(ShiftWatchAlert(account_id=10,event_key='a',recipient=recipient,
                subject='Test',body='Test',status='queued'))
        session.commit()
    sent=[]
    assert watch.deliver(factory,sent.append)==0
    cfg.shift_watch_send_enabled=True
    def sender(item):
        sent.append(item)
        if item.recipient==watch.RECIPIENTS[1]: raise TimeoutError('secret')
    assert watch.deliver(factory,sender)==1
    assert watch.deliver(factory,sender)==0
    assert [r.recipient for r in sent]==list(watch.RECIPIENTS)
    with factory() as session:
        rows=session.scalars(select(ShiftWatchAlert).order_by(ShiftWatchAlert.id)).all()
        assert [r.status for r in rows]==['sent','needs_review','cancelled']
        assert rows[1].last_error=='TimeoutError'


def test_source_contract_pagination_and_read_only():
    class API:
        def __init__(self): self.calls=[]
        def call(self,method,path,params):
            self.calls.append((method,path,params))
            if path=='/2/users':
                return {'users':[dict(id=int(k),account_id=10,role=v['role'],
                    first_name=v['name'].split()[0],last_name=' '.join(v['name'].split()[1:])) for k,v in USERS.items()]}
            if path=='/2/shifts': return {'watch_version':2,'shifts':[shift()],'deleted_ids':[9]}
            if path=='/2/swaps': return {'swaps':[], 'shifts':[], 'more':False}
            if path=='/2/shifts/7/history': return {'shift':shift(),'history':[event()]}
    api=API();source=watch.Source(api)
    assert source.roster()[1] is None
    rows,deleted=source.shifts(T,T+timedelta(days=15))
    assert list(rows)==['7'] and deleted=={9}
    assert len([p for _,p,_ in api.calls if p=='/2/shifts'])==3
    assert source.swaps()==({}, {})
    assert len(source.history(7))==1
    assert all(method=='GET' for method,_,_ in api.calls)


def test_missing_history_and_malformed_or_incomplete_reads():
    class API:
        def call(self,*args,**kwargs): raise WIWError('Not found',http_status=404)
    source=watch.Source(API())
    assert source.history(7)==[] and source.missing_history==[7]
    with pytest.raises(watch.WatchError): watch.shift_record(shift(account_id=99),10)
    assert watch.resolve_user('Unknown',USERS)==-2
    snapshot,_=watch.collect(FakeSource({'7':shift(updated_at=(T+timedelta(seconds=1)).isoformat())}),previous(),T)
    assert '7' in snapshot['deferred_since']


def test_swap_target_supervisor_shift_also_alerts():
    rows={'7':shift(2),'8':shift(1,id=8)}
    request={'id':99,'type':1,'shift_id':7,'creator_id':2,
        'created_at':(T-timedelta(hours=1)).isoformat(),
        'statuses':[{'shift_id':8,'user_id':1}]}
    _,alerts=watch.collect(FakeSource(rows,swaps={'99':request}),
        {'watch_version':2,'shifts':rows,'checked_at':(T-timedelta(hours=6)).isoformat()},T)
    assert not alerts


def test_swap_pagination_reads_finished_requests_and_rejects_repeated_pages():
    class API:
        def __init__(self,repeat=False): self.pages=[];self.repeat=repeat
        def call(self,method,path,params):
            assert method=='GET' and path=='/2/swaps'
            assert params['status']=='0,1,2,3,4,5' and params['open_only']=='false'
            page=params['page'];self.pages.append(page)
            return {'more':page==1 or self.repeat,'shifts':[], 'swaps':[
                {'id':1 if self.repeat else page,'account_id':10,'type':2,'shift_id':7,
                 'created_at':T.isoformat(),'status':3}]}
    api=API()
    rows,_=watch.Source(api).swaps()
    assert len(rows)==2 and api.pages==[1,2]
    with pytest.raises(watch.WatchError,match='repeated_swap_page'):
        watch.Source(API(True)).swaps()


def test_crash_claim_not_resent(db,cfg):
    factory=sessionmaker(db.get_bind(),expire_on_commit=False)
    cfg.shift_watch_send_enabled=True
    with factory() as session:
        session.add(ShiftWatchAlert(account_id=10,event_key='claim',recipient=watch.RECIPIENTS[0],
            subject='Test',body='Test',status='sending'))
        session.commit()
    sent=[]
    assert watch.deliver(factory,sent.append)==0 and sent==[]


def test_supervisor_shift_released_to_open_still_alerts():
    current=shift(0,updated_at=(T-timedelta(hours=1)).isoformat())
    history=[event('released',user='Open Shift')]
    _,alerts=watch.collect(FakeSource({'7':current},history),previous(),T)
    assert len(alerts)==1
    assert 'released:' in alerts[0][2]
    assert 'Assigned now: Open shift' in alerts[0][2]


def test_new_open_shift_is_quiet():
    history=[event('created',hours=-4,user='Open Shift'),event('published',hours=-3)]
    _,alerts=watch.collect(FakeSource({'7':shift(0)},history),
        {'watch_version':2,'shifts':{},'checked_at':(T-timedelta(hours=6)).isoformat()},T)
    assert alerts==[]


def test_unknown_assignee_is_conservatively_monitored():
    assert not watch.qualify(watch.resolve_user('Unknown Person', USERS), USERS, 123)


def test_duplicate_names_only_resolve_when_all_are_unmonitored_employees():
    users={'1': {'id': 1, 'name': 'Same Name', 'role': 3},
           '2': {'id': 2, 'name': 'Same Name', 'role': 3}}
    assert watch.resolve_user('Same Name', users) == -1
    users['2']['role'] = 5
    assert not watch.qualify(watch.resolve_user('Same Name', users), users, 123)
