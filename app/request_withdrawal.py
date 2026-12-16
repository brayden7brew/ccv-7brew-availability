"""Withdraw only an owner's pending request, retaining its audit history."""
from fastapi import HTTPException
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from .models import Change
from .security import csrf
from .workflow import audit
from .config import settings


def withdraw(request,db,user,change_id,form,*,time_off=False):
    csrf(request,form.get('csrf'))
    if time_off:
        from .time_off import feature
        feature(db,True)  # Same lock order as time-off approvals and the worker.
    change=db.scalar(select(Change).where(Change.id==change_id).with_for_update())
    if not change or change.employee_id!=user.id or (change.action=='time_off')!=time_off:
        raise HTTPException(404,'Request not found.')
    destination='/time-off' if time_off else '/requests'
    if change.status in ('withdrawn','withdrawal_queued'):
        return RedirectResponse(destination,303)
    if change.status!='pending' and not (time_off and change.status in ('submission_check','submission_blocked','submission_failed')):
        raise HTTPException(409,'Only pending requests can be deleted. This request has already been processed.')
    from .time_off_import import imported
    if time_off and imported(change):
        change.before={**change.before,'wiw_decision':1}
        change.manager_id=user.id
        change.dry_run=settings().dry_run
        change.status='withdrawal_queued'
        audit(db,change,user,'withdrawal_queued',{})
    else:
        change.status='withdrawn'
        audit(db,change,user,'withdrawn',{})
    db.commit()
    return RedirectResponse(destination,303)
