from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from app.models import Change, User, Blackout
from app.config import settings
from app.time_off_submission import process_submission
from test_time_off import API, blackout, request, pilot
from test_portal import sign_in


def test_submission_never_calls_wiw_and_cannot_be_approved_before_check(client,db,pilot,monkeypatch):
    blackout(db,10)
    def forbidden(*args,**kwargs): raise AssertionError('Network on submission')
    monkeypatch.setattr('app.time_off.WIW',forbidden)
    saved=request(client,db)
    assert saved.status=='submission_check'
    token=sign_in(client,'manager@test.local')
    client.post(f'/time-off/{saved.id}/decision',data={'csrf':token,'decision':'approve'})
    db.refresh(saved);assert saved.status=='submission_check'
    db.rollback()
    api=API()
    assert process_submission(sessionmaker(db.bind,expire_on_commit=False),lambda:api)==1
    db.refresh(saved);assert saved.status=='pending'
    assert not api.writes


def test_withdraw_during_network_check_is_not_resurrected(client,db,pilot,monkeypatch):
    monkeypatch.setattr(settings(),'wiw_mode','live')
    blackout(db,10);saved=request(client,db)
    token=sign_in(client)
    class Cancel(API):
        def call(self,*args,**kwargs):
            response=client.post(f'/time-off/{saved.id}/withdraw',data={'csrf':token})
            assert response.status_code==200
            return super().call(*args,**kwargs)
    assert process_submission(sessionmaker(db.bind,expire_on_commit=False),Cancel)==1
    db.refresh(saved);assert saved.status=='withdrawn'


def test_blackout_edit_during_network_is_rechecked_without_more_network(client,db,pilot,monkeypatch):
    monkeypatch.setattr(settings(),'wiw_mode','live')
    row=blackout(db,10);saved=request(client,db)
    class Edit(API):
        calls=0
        def call(self,*args,**kwargs):
            self.calls+=1
            assert self.calls==1
            row.maximum=0;db.commit()
            return super().call(*args,**kwargs)
    assert process_submission(sessionmaker(db.bind,expire_on_commit=False),Edit)==1
    db.refresh(saved);assert saved.status=='submission_blocked'


def test_expired_lease_recovers_after_restart(client,db,pilot):
    blackout(db,10);saved=request(client,db)
    saved.before={'submission_claim':'old-worker','submission_next_check':0};db.commit()
    assert process_submission(sessionmaker(db.bind,expire_on_commit=False),API)==1
    db.refresh(saved);assert saved.status=='pending'


def test_submission_does_not_take_global_approval_lock(client,db,pilot,monkeypatch):
    import app.time_off as module
    original=module.feature
    def unlocked(db,lock=False):
        assert not lock, 'Employee submission must not wait for a stand approval lock'
        return original(db,lock)
    monkeypatch.setattr(module,'feature',unlocked)
    assert request(client,db).status=='pending'


def test_postgres_workers_claim_submission_once(client,db,pilot,monkeypatch):
    import pytest
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    if db.bind.dialect.name!='postgresql': pytest.skip('Requires PostgreSQL row locking')
    monkeypatch.setattr(settings(),'wiw_mode','live')
    blackout(db,10);saved=request(client,db);db.rollback()
    entered=Event();release=Event()
    class Slow(API):
        def call(self,*args,**kwargs):
            entered.set()
            assert release.wait(5)
            return super().call(*args,**kwargs)
    factory=sessionmaker(db.bind,expire_on_commit=False)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first=pool.submit(process_submission,factory,Slow)
        try:
            assert entered.wait(5)
            assert pool.submit(process_submission,factory,API).result(timeout=2)==0
        finally: release.set()
        assert first.result(timeout=5)==1
    db.refresh(saved);assert saved.status=='pending'
