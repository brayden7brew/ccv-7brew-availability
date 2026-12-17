from copy import deepcopy
from datetime import timedelta
from test_shift_watch import T, shift, event, FakeSource
from app import shift_watch as watch

WATCHED=53152284
OTHER=999
USERS={str(WATCHED): {'id':WATCHED,'name':'Jayleen Medrano','role':5},
       str(OTHER): {'id':OTHER,'name':'Other Person','role':5}}

class Source(FakeSource):
    def roster(self): return deepcopy(USERS),None

def previous(row):
    return {'watch_version':2,'shifts':{'7':row},'checked_at':(T-timedelta(hours=6)).isoformat()}

def test_published_hours_change_alerts_even_if_other_person_edited(monkeypatch):
    monkeypatch.setattr(watch,'settings',lambda: type('C',(),{'shift_watch_future_days':365})())
    before=shift(WATCHED)
    after=shift(WATCHED,end_time='2026-12-01T19:00:00-05:00',updated_at=(T-timedelta(hours=1)).isoformat())
    _,alerts=watch.collect(Source({'7':after},[event('time_changed')]),previous(before),T)
    assert len(alerts)==1

def test_other_people_and_unrelated_edits_are_not_alerted(monkeypatch):
    monkeypatch.setattr(watch,'settings',lambda: type('C',(),{'shift_watch_future_days':365})())
    for uid,kind in [(OTHER,'time_changed'),(WATCHED,'position_changed')]:
        before=shift(uid)
        after=shift(uid,notes='Changed',updated_at=(T-timedelta(hours=1)).isoformat())
        _,alerts=watch.collect(Source({'7':after},[event(kind)]),previous(before),T)
        assert not alerts

def test_old_snapshot_rebaselines_without_historical_alerts(monkeypatch):
    monkeypatch.setattr(watch,'settings',lambda: type('C',(),{'shift_watch_future_days':365})())
    before=shift(WATCHED)
    after=shift(WATCHED,end_time='2026-12-01T19:00:00-05:00')
    old=previous(before); old.pop('watch_version')
    snapshot,alerts=watch.collect(Source({'7':after},[event('time_changed')]),old,T)
    assert not alerts and snapshot['watch_version']==2

def test_active_duplicate_name_resolves_without_archived_account():
    users={'1':{'id':1,'name':'Miles Adams','role':5,'active':True},
           '2':{'id':2,'name':'Miles Adams','role':3,'active':False}}
    assert watch.resolve_user('Miles Adams',users)==1
