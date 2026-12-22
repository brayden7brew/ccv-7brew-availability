"""Read-only, retryable blackout validation for durably saved submissions."""
from copy import deepcopy
import json
from time import time, monotonic
from uuid import uuid4
from sqlalchemy import select, func
from .db import SessionLocal
from .models import Change, User
from .wiw import WIW, WIWError
from .workflow import audit


class CachedReads:
    """Replay the fetched snapshot under the short final database lock.

    A changed stand/date/roster requiring a new read defers another check rather
    than doing network I/O while holding the submissions lock.
    """
    def __init__(self, api):
        self.api=api
        self.values={}
        self.replay=False

    def fetch(self, method, args, kwargs):
        key=json.dumps([method,args,kwargs],sort_keys=True)
        if key not in self.values:
            if self.replay: raise WIWError('Blackout inputs changed.',reason='retry_check')
            self.values[key]=getattr(self.api,method)(*args,**kwargs)
        return deepcopy(self.values[key])

    def read(self,*args,**kwargs): return self.fetch('read',args,kwargs)

    def call(self,method,*args,**kwargs):
        if method!='GET': raise ValueError('Submission checks must be read-only.')
        return self.fetch('call',(method,*args),kwargs)


def process_submission(factory=SessionLocal,api_factory=WIW):
    from .time_off import feature, enabled, check_capacity, BlackoutFull, interval
    from .weekly import local_today
    claim=str(uuid4())
    with factory() as db:
        # No global settings lock during network work; the lease survives restarts.
        change=db.scalar(select(Change).where(Change.action=='time_off',
            Change.status=='submission_check',
            func.coalesce(Change.before['submission_next_check'].as_float(),0)<=time())
            .order_by(Change.id).with_for_update(skip_locked=True).limit(1))
        if change is None: return 0
        state=feature(db)
        if not state or not state.enabled: return 0
        change.before={**change.before,'submission_claim':claim,'submission_next_check':time()+300}
        change_id=change.id
        db.commit()

    error=None
    try:
        api=api_factory()
        api.deadline=monotonic()+120
        cached=CachedReads(api)
        with factory() as db:
            change=db.get(Change,change_id);person=db.get(User,change.employee_id)
            try: check_capacity(db,cached,person,change.proposed)
            except BlackoutFull: pass  # Reassess local reservations under the lock below.
        cached.replay=True
    except Exception as exc:
        error=exc

    with factory() as db:
        from .time_off import lock_request
        change=lock_request(db,change_id)
        if change is None: return 1
        if (change.status!='submission_check' or change.before.get('submission_claim')!=claim): return 1
        person=db.get(User,change.employee_id)
        if not enabled(db,person):
            # Disabled/archived users must never progress to approval.
            change.status='submission_failed'
            audit(db,change,person,'submission_check_failed',{'reason':'access_changed'})
        elif (person.location!=change.location or person.wiw_user_id!=change.wiw_user_id
              or interval(change.proposed)[0].date()<=local_today()):
            change.status='submission_failed'
            audit(db,change,person,'submission_check_failed',{'reason':'mapping_or_date_changed'})
        else:
            try:
                if error: raise error
                check_capacity(db,cached,person,change.proposed)
            except BlackoutFull as exc:
                change.status='submission_blocked'
                change.before={**change.before,'submission_message':str(exc.detail)}
                audit(db,change,person,'submission_blocked',{'reason':'blackout_full'})
            except Exception:
                # GET-only work is safe to retry. Keep original form and submission
                # timestamp; the health monitor escalates checks older than an hour.
                change.before={**change.before,'submission_next_check':time()+60}
            else:
                change.status='pending'
                audit(db,change,person,'submission_checked',{})
                audit(db,change,person,'submitted',{})
        db.commit()
    return 1
