"""Explicit, one-time import of existing pending WIW requests. Never creates WIW records."""
from datetime import timedelta, time
from zoneinfo import ZoneInfo
from dateutil.parser import parse
from sqlalchemy import select
from .config import settings
from .models import User, Change
from .workflow import audit
from .wiw import WIWError


def signature(record):
    dates=tuple(parse(record[k]) for k in ('start_time','end_time'))
    if any(d.tzinfo is None for d in dates) or dates[1]<=dates[0]:
        raise ValueError('WIW request has invalid date boundaries.')
    return (tuple(record[k] for k in ('id','account_id','user_id','type_id','paid'))
            + dates + (record.get('hours'),record.get('is_all_day')))


def imported(change):
    return change.before.get('wiw_import') is True


def import_requests(db, actor, ids, api, apply=False):
    from .time_off import feature, interval, overlaps, RESERVED
    from .weekly import local_today
    if not actor.active or actor.role != 'admin':
        raise ValueError('An active administrator must import requests.')
    if settings().wiw_mode != 'live' or settings().dry_run:
        raise ValueError('Import requires live mode.')
    state=feature(db,True)
    if not state or not state.enabled: raise ValueError('Time off is disabled.')
    report=[]
    for request_id in sorted(set(ids)):
        existing=db.scalar(select(Change).where(Change.action=='time_off',Change.event_id==request_id))
        if existing:
            report.append({'wiw_id':request_id,'result':'already linked','portal_id':existing.id})
            continue
        body=api.call('GET',f'/2/requests/{request_id}')
        record=body['request']
        if (record['id']!=request_id or record['account_id']!=settings().wiw_account_id
                or record.get('status')!=0 or record.get('user_status')!=0):
            raise ValueError(f'Request {request_id} is no longer pending in this WIW account.')
        signature(record)  # Require every identity/date field before saving.
        users=list(db.scalars(select(User).where(User.wiw_user_id==record['user_id'],User.active.is_(True))))
        if len(users)!=1 or not users[0].location:
            raise ValueError(f'Request {request_id} has no unique active portal employee/stand.')
        person=users[0];zone=ZoneInfo(settings().business_timezone)
        start=parse(record['start_time']).astimezone(zone);end=parse(record['end_time']).astimezone(zone)
        full=record.get('is_all_day') in (1,True)
        if full:
            if start.time()!=time() or end.time()!=time(23,59,59):
                raise ValueError(f'Request {request_id} has unexpected full-day boundaries.')
            end+=timedelta(seconds=1)
        if start.date()<=local_today() or end<=start:
            raise ValueError(f'Request {request_id} needs date review.')
        proposed={'start':start.isoformat(),'end':end.isoformat(),'full_day':full}
        others=db.scalars(select(Change).where(Change.employee_id==person.id,Change.action=='time_off',
            Change.status.in_(('pending',)+RESERVED))).all()
        overlapping=[c for c in others if overlaps(start,end,*interval(c.proposed))]
        match=overlapping[0] if len(overlapping)==1 else None
        link=(match is not None and match.status=='pending' and match.event_id is None
              and interval(match.proposed)==(start,end) and match.proposed['full_day']==full)
        conflicts=[c.id for c in overlapping]
        if conflicts and not link:
            report.append({'wiw_id':request_id,'employee':person.name,'result':'overlap; skipped','portal_ids':conflicts})
            continue
        messages=body.get('messages',[])
        reason='\n\n'.join(m['content'] for m in messages if m.get('user_id')==person.wiw_user_id
            and m.get('request_id')==request_id and m.get('actor')==0 and m.get('content'))
        if link:
            if apply:
                match.event_id=request_id
                match.before={**match.before,'wiw_import':True,'request':record}
                if reason and reason not in match.employee_note:
                    match.employee_note += '\n\nOriginal WIW reason: '+reason
                audit(db,match,actor,'linked_from_wiw',{'wiw_id':request_id})
            report.append({'wiw_id':request_id,'employee':person.name,'result':'linked' if apply else 'ready to link',
                'portal_id':match.id})
            continue
        change=Change(employee_id=person.id,location=person.location,secondary_location=person.secondary_location,
            wiw_user_id=person.wiw_user_id,event_id=request_id,action='time_off',status='pending',
            proposed=proposed,before={'wiw_import':True,'request':record},
            read_start=proposed['start'],read_end=proposed['end'],
            employee_note=reason or 'No reason provided in When I Work.',created=parse(record['created_at']))
        if apply:
            db.add(change);db.flush()
            # Migration is not a new employee submission; avoid duplicate emails.
            audit(db,change,actor,'imported_from_wiw',{'wiw_id':request_id})
        report.append({'wiw_id':request_id,'employee':person.name,'stand':person.location,
            'result':'imported' if apply else 'ready','portal_id':change.id if apply else None})
    if apply: db.commit()
    return report


def process_imported(db, actor, change, api):
    """Update only the original pending request; never retry an uncertain write."""
    from .time_off import check_capacity, interval, blackout_override_active
    from .weekly import local_today
    target=change.before.get('wiw_decision',2)
    if target not in (1,2,4): raise WIWError('Invalid imported request decision.')
    if target==1 and (change.status!='withdrawal_queued' or actor.id!=change.employee_id):
        raise WIWError('Only the requester can cancel their pending imported request.')
    original=change.before['request']
    if change.event_id!=original['id']: raise WIWError('Imported request link changed.')
    current=api.call('GET',f'/2/requests/{change.event_id}').get('request')
    # A manager may have already completed this exact approval directly in WIW.
    if (target==2 and current and current.get('status')==current.get('user_status')==2
            and not settings().dry_run and settings().wiw_mode=='live'
            and current.get('account_id')==settings().wiw_account_id
            and current.get('user_id')==change.wiw_user_id
            and signature(current)==signature(original)
            and current.get('days_requested')==original.get('days_requested')):
        start,end=interval(change.proposed)
        if (parse(current['start_time'])==start and
                parse(current['end_time'])==end-timedelta(seconds=int(change.proposed['full_day']))):
            change.status='reconciled_applied'
            audit(db,change,actor,'reconciled_applied',{'wiw_id':change.event_id,
                  'reason':'Matching approval already recorded in When I Work.'})
            db.commit()
            return
    if (not current or signature(current)!=signature(original) or current.get('status')!=0
            or current.get('user_status')!=0):
        raise WIWError('The original WIW request changed. Review it before deciding.')
    if target==2:
        if interval(change.proposed)[0].date()<=local_today(): raise WIWError('The requested date has passed.')
        if not blackout_override_active(db,actor,change):
            check_capacity(db,api,db.get(User,change.employee_id),change.proposed,exclude=change.id)
    if settings().dry_run or settings().wiw_mode!='live': raise WIWError('Live mode is required.')
    change.status='applying'
    audit(db,change,actor,'operation_started',{'action':'update_time_off','wiw_id':change.event_id,'status':target})
    db.commit()
    response=api.call('PUT',f'/2/requests/{change.event_id}',payload={'status':target})
    for record in (response.get('request'),api.call('GET',f'/2/requests/{change.event_id}').get('request')):
        if (not record or signature(record)!=signature(original) or record.get('status')!=target
                or record.get('user_status')!=target):
            raise WIWError('WIW did not confirm the original time-off request decision.')
    change.status='applied' if target==2 else 'withdrawn' if target==1 else 'rejected'
    audit(db,change,actor,'approved' if target==2 else 'withdrawn' if target==1 else 'rejected',{'wiw_id':change.event_id})
    db.commit()
