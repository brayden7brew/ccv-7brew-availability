from copy import deepcopy
from datetime import date
import pytest
from app.truncated_delete_recovery import replacement_plan
from app.event_identity import finite_occurrences


def state():
    def event(key,day,start,end,rule,full=False):
        return dict(id=key,type=1,start_time=f'2026-11-{day:02d}T{start}:00-05:00',
            end_time=f'2026-11-{day+1 if full else day:02d}T{end}:00-05:00',
            all_day=full,recurrence=f'FREQ=WEEKLY;BYDAY={rule}')
    original=[event(683,8,'00:00','00:00','SU',True),event(684,9,'00:00','00:00','MO',True),
              event(688,3,'05:00','17:30','TU'),event(689,4,'05:00','14:00','WE'),
              event(692,5,'05:00','12:00','TH'),event(696,6,'05:00','14:00','FR'),
              event(703,7,'05:00','11:00','SA'),event(707,7,'20:00','23:00','SA')]
    current=deepcopy(original[2:]); current[0]['recurrence']='FREQ=WEEKLY;UNTIL=20261105T045959Z;BYDAY=TU'
    future=[dict(type=1,start_time='2026-11-22T12:00:00-05:00',end_time='2026-11-22T23:00:00-05:00',all_day=False,recurrence='FREQ=WEEKLY;BYDAY=SU')]
    return original,current,future


def plan(original,current,future):
    return replacement_plan(original,current,{683,684},688,date(2026,11,22),future,date(2026,11,11))


def test_restore_missing_upcoming_days_without_redeleting_history():
    old,current,future=state()
    ops,retained,count,past=plan(old,current,future)
    assert count==3 and len(past)==3
    assert [p['payload']['start_time'][:10] for p in ops[:3]]==['2026-11-15','2026-11-16','2026-11-17']
    assert sum(op['action']=='update' for op in ops)==5
    assert not any(op['action']=='delete' for op in ops)
    assert ops[-1]['payload']==future[0]
    from datetime import datetime
    from zoneinfo import ZoneInfo
    cutoff=datetime(2026,11,22,tzinfo=ZoneInfo('America/New_York'))
    wanted=finite_occurrences(old,before=cutoff)
    restored=finite_occurrences(retained+[op['payload'] for op in ops[:count]])
    from collections import Counter
    assert restored+Counter(past)==wanted
    assert current==state()[1], 'Planning must not mutate WIW snapshots'


@pytest.mark.parametrize('mutation',['extra','hours','unattempted','extended','missing'])
def test_refuses_unexplained_changes(mutation):
    old,current,future=state()
    if mutation=='extra': current.append({**current[-1],'id':999})
    if mutation=='hours': current[0]['end_time']='2026-11-03T18:00:00-05:00'
    if mutation=='unattempted': current[1]['notes']='changed elsewhere'
    if mutation=='extended': current[0]['recurrence']='FREQ=WEEKLY;BYDAY=TU;UNTIL=20261201T045959Z'
    if mutation=='missing': current.pop()
    with pytest.raises(ValueError): plan(old,current,future)


@pytest.mark.parametrize('external_case', ['none', 'historical', 'window', 'changed', 'future', 'unaccounted', 'rescheduled'])
def test_preview_then_apply_journals_and_verifies_complete_repair(db,monkeypatch,external_case):
    from datetime import datetime, timezone
    from sqlalchemy import select
    from app.models import User,Change,Audit,ManagedEvent,WeeklySchedule
    from app.config import settings
    from app.weekly import event_plan
    from app.truncated_delete_recovery import repair_truncated_delete
    from app.wiw import WIWError
    monkeypatch.setattr(settings(),'dry_run',False)
    monkeypatch.setattr(settings(),'wiw_mode','live')
    monkeypatch.setattr('app.truncated_delete_recovery.local_today',lambda:date(2026,11,11))
    monkeypatch.setattr('app.weekly.local_today',lambda:date(2026,11,11))
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None): return datetime(2026,11,11,5,tzinfo=timezone.utc)
    monkeypatch.setattr('app.truncated_delete_recovery.datetime',Clock)
    old,current,future=state()
    external=[]
    if external_case not in ('none','rescheduled'):
        external=[dict(id=139,type=1,start_time='2026-08-03T00:00:00-04:00',
            end_time='2026-08-04T00:00:00-04:00',all_day=True,
            recurrence='FREQ=WEEKLY;UNTIL=20261102T045959Z;BYDAY=MO')]
        if external_case == 'future':
            external[0]['recurrence']='FREQ=WEEKLY;UNTIL=20261202T045959Z;BYDAY=MO'
        old += deepcopy(external)
        current += deepcopy(external)
        if external_case == 'changed': current[-1]['notes']='edited elsewhere'
        if external_case == 'window':
            old[-1]['events']=[{'start':'2026-08-03T00:00:00-04:00'}]
            external[-1]['events']=deepcopy(old[-1]['events'])
            current[-1]['events']=[]
    old_days=[dict(mode='none'),dict(mode='none'),dict(mode='unavailable',start='05:00',end='17:30'),
              dict(mode='unavailable',start='05:00',end='14:00'),dict(mode='unavailable',start='05:00',end='12:00'),
              dict(mode='unavailable',start='05:00',end='14:00'),
              dict(mode='unavailable',ranges=[dict(start='05:00',end='11:00'),dict(start='20:00',end='23:00')])]
    old_profile=dict(effective_date='2026-11-03',days=old_days)
    proposed=dict(effective_date='2026-11-22',days=[dict(mode='unavailable',start='12:00',end='23:00')]+[dict(mode='all_day')]*6)
    previous=Change(employee_id=1,location='North',wiw_user_id=1,action='weekly',proposed=old_profile,
        before={},read_start='',read_end='',status='applied',dry_run=False)
    db.add(previous);db.flush()
    schedule=WeeklySchedule(employee_id=1,change_id=previous.id,effective_date=date(2026,11,3),days=old_days,dry_run=False)
    db.add(schedule);db.flush()
    change=Change(employee_id=1,location='North',secondary_location='',wiw_user_id=1,action='weekly',proposed=proposed,
        before={'timeline_ids':[schedule.id]},read_start='2026-11-04T00:00:00-05:00',read_end='2027-11-23T00:00:00-05:00',
        status='needs_reconciliation',manager_id=2,dry_run=False)
    db.add(change);db.flush()
    order=[684,683,688,692,689,696,707,703]
    ops=[{'action':'delete','event_id':key} for key in order]+[
        {'action':'create','payload':p,'rfc_dates':True} for p in event_plan([old_profile,proposed],today=date(2026,11,4))]
    db.add(Audit(change_id=change.id,actor_id=2,event='approved',created=datetime(2026,11,4,17,tzinfo=timezone.utc),
        details={'operations':ops,'pre_write_state':{'availabilityevents':old},'managed_event_snapshots':old,'retained_external_events':external if external_case != 'unaccounted' else []}))
    db.flush()
    for i in range(3):
        db.add(Audit(change_id=change.id,actor_id=2,event='operation_started',details={'index':i,'operation':ops[i]}));db.flush()
        db.add(Audit(change_id=change.id,actor_id=2,event='write_uncertain' if i==2 else 'operation_succeeded',details={'index':i}));db.flush()
    for event in old[:8]: db.add(ManagedEvent(employee_id=1,event_id=event['id'],snapshot=event,active=event['id'] not in (683,684)))
    db.get(User,2).role='admin';db.commit()
    class Provider:
        def __init__(self): self.events={e['id']:deepcopy(e) for e in current};self.writes=[];self.key=1000
        def read(self,*args): return {'availabilityevents':deepcopy(list(self.events.values()))}
        def get(self,key,*args):
            if key not in self.events: raise WIWError('absent',reason='http_error',http_status=404)
            return deepcopy(self.events[key])
        def weekly_operation(self,c,op):
            self.writes.append(deepcopy(op))
            if op['action']=='update':
                self.events[op['event_id']].update(op['payload'])
                return {'availabilityevents':[deepcopy(self.events[op['event_id']])]}
            assert op['action']=='create'
            self.key+=1;self.events[self.key]={'id':self.key,**op['payload']}
            return {'availabilityevent':deepcopy(self.events[self.key])}
    api=Provider();actor=db.get(User,2)
    if external_case in ('changed','future','unaccounted'):
        with pytest.raises(ValueError): repair_truncated_delete(db,actor,change.id,api,apply=True)
        assert not api.writes and change.status=='needs_reconciliation'
        return
    kwargs={}
    if external_case=='rescheduled':
        monkeypatch.setattr('app.truncated_delete_recovery.local_today',lambda:date(2026,11,22))
        kwargs={'effective_date':'2026-11-23'}
    preview=repair_truncated_delete(db,actor,change.id,api,**kwargs)
    if external_case!='rescheduled':
        assert preview['restore_occurrences']==3 and preview['past_missing_occurrences_not_recreated']==3
    else:
        assert preview['start']=='2026-11-23'
        assert change.proposed==proposed
    assert not api.writes and change.status=='needs_reconciliation'
    result=repair_truncated_delete(db,actor,change.id,api,apply=True,**kwargs)
    assert result.status=='applied'
    if external_case=='rescheduled':
        assert result.proposed['effective_date']=='2026-11-23'
        assert result.proposed['days']==proposed['days']
        assert db.scalar(select(Audit).where(Audit.change_id==change.id,Audit.event=='recovery_start_changed'))
    for event in external:
        assert api.events[event['id']] == next(e for e in current if e['id']==event['id'])
        assert not any(op.get('event_id') == event['id'] for op in api.writes)
    assert db.scalar(select(WeeklySchedule).where(WeeklySchedule.change_id==change.id))
    assert all(not m.active for m in db.scalars(select(ManagedEvent).where(ManagedEvent.event_id.in_(order))))
    with pytest.raises(ValueError): repair_truncated_delete(db,actor,change.id,api,apply=True)


def test_november_15_repair_preserves_legacy_history_and_saturday():
    # Request 146: only Nov 8/9 were lost; Nov 14 must remain until handover.
    legacy=[dict(id=139,type=1,start_time='2026-08-03T00:00:00-04:00',
        end_time='2026-08-04T00:00:00-04:00',all_day=True,
        recurrence='FREQ=WEEKLY;UNTIL=20261102T045959Z;BYDAY=MO'),
        dict(id=192,type=1,start_time='2026-08-09T05:00:00-04:00',
        end_time='2026-08-09T14:00:00-04:00',all_day=False,
        recurrence='FREQ=WEEKLY;UNTIL=20261102T045959Z;BYDAY=SU')]
    original=legacy+[
        dict(id=589,type=1,start_time='2026-11-08T05:00:00-05:00',end_time='2026-11-08T15:00:00-05:00',all_day=False,recurrence='FREQ=WEEKLY;BYDAY=SU'),
        dict(id=590,type=1,start_time='2026-11-02T00:00:00-05:00',end_time='2026-11-03T00:00:00-05:00',all_day=True,recurrence='FREQ=WEEKLY;BYDAY=MO'),
        dict(id=592,type=1,start_time='2026-11-07T18:00:00-05:00',end_time='2026-11-07T23:00:00-05:00',all_day=False,recurrence='FREQ=WEEKLY;BYDAY=SA')]
    current=deepcopy(legacy+original[3:])
    current[2]['recurrence']='FREQ=WEEKLY;UNTIL=20261105T045959Z;BYDAY=MO'
    from app.weekly import event_plan
    days=[{'mode':'none'} if i in (0,1,4) else {'mode':'all_day'} for i in range(7)]
    future=event_plan([{'effective_date':'2026-11-15','days':days}],today=date(2026,11,11))
    ops,retained,restored,past=replacement_plan(original,current,{589},590,date(2026,11,15),future,date(2026,11,11))
    assert restored == 0 and len(past)==2
    assert len(future)==3
    assert [op['event_id'] for op in ops if op['action']=='update']==[592]
    assert all(event in retained for event in legacy)
    saturday=finite_occurrences([e for e in retained if e['id']==592])
    assert {key[1][:10] for key in saturday}=={'2026-11-07','2026-11-14'}


def test_repair_does_not_recreate_occurrence_that_already_started_today():
    from datetime import datetime, timezone
    old,current,future=state()
    ops,retained,restored,past=replacement_plan(old,current,{683,684},688,
        date(2026,11,22),future,date(2026,11,17),
        recovery_at=datetime(2026,11,17,18,tzinfo=timezone.utc))
    assert restored == 0
    assert not any(op['action']=='create' and op['payload'] != future[0] for op in ops)
    assert any(key[1].startswith('2026-11-17') for key in past)
