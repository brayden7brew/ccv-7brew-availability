"""Stand-scoped time off with durable approval reservations and blackout checks."""
from datetime import date, datetime, time, timedelta
import re
from zoneinfo import ZoneInfo
from time import monotonic
from concurrent.futures import ThreadPoolExecutor
from starlette.concurrency import run_in_threadpool
from dateutil.parser import parse
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select, or_
from .db import get_db, SessionLocal
from .models import User, Scope, Change, Audit, Blackout, TimeOffSettings, AdminAudit
from .security import current_user, csrf
from .config import settings
from .weekly import local_today
from .blackout_snapshot import local_counts
from .workflow import audit
from .wiw import WIW, WIWError
from .time_off_wiw import read_requests, unpaid_type, verify
from .time_off_policy import is_brenda, requires_brenda, is_leadership_reviewer

router=APIRouter()
PERIODS={'all_day':(5,23,'Whole day · 5 AM–close'),'morning':(5,12,'Morning · 5 AM–noon'),'afternoon':(12,17,'Afternoon · noon–5 PM'),
         'evening':(17,23,'Evening · 5 PM–close')}
RESERVED=('queued','preparing','applying','needs_reconciliation','applied','reconciled_applied','approved_dry_run')


def feature(db,lock=False):
    query=select(TimeOffSettings).where(TimeOffSettings.id==1)
    return db.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)


def enabled(db,user):
    state=feature(db)
    return bool(state and state.enabled and user.active and (state.everyone or user.time_off_access))


def blackout_enabled(db,user):
    state=feature(db)
    return bool(state and state.enabled and user.active and blackout_stands(db,user))


def actor_for(request,db,*,management=False):
    user=current_user(request,db)
    if not (enabled(db,user) or (management and blackout_enabled(db,user))): raise HTTPException(403,'Time off is not enabled for your account.')
    return user


def stands(db,user):
    if user.role not in ('admin','manager'): return []
    return list(db.scalars(select(Scope.location).where(Scope.manager_id==user.id)))


def blackout_stands(db,user):
    if user.role=='admin':
        from .locations import location_choices
        return [name for name in location_choices(db) if name]
    return stands(db,user)


def can_manage_all_blackouts(db,user):
    from .locations import location_choices
    locations={name for name in location_choices(db) if name}
    return bool(locations and locations.issubset(set(blackout_stands(db,user))))


def can_review(db,user,change,locations=None):
    person=db.get(User,change.employee_id)
    if requires_brenda(person):
        return is_leadership_reviewer(user) and user.id!=change.employee_id
    return (user.active and user.role in ('manager','admin') and change.location in (stands(db,user) if locations is None else locations)
            and (user.id!=change.employee_id or user.role=='admin'))


def can_view(db,user,change,locations=None):
    return bool(user.active and (user.id==change.employee_id or user.role=='admin'
                or can_review(db,user,change,locations)))


class BlackoutFull(HTTPException):
    pass


def can_override_blackout(db,user,change):
    return bool(is_leadership_reviewer(user) and user.id!=change.employee_id
                and requires_brenda(db.get(User,change.employee_id)))


def blackout_failure(db,change):
    if change.status=='submission_blocked':
        return change.before.get('submission_message')
    if change.status!='approval_failed': return None
    failure=db.scalar(select(Audit).where(Audit.change_id==change.id,Audit.event=='approval_failed')
                      .order_by(Audit.id.desc()).limit(1))
    details=(failure.details or {}) if failure else {}
    message=details.get('message','')
    # Recognize the earlier saved capacity error as well as new structured errors.
    if isinstance(message,str) and (details.get('reason')=='blackout_full' or
        re.fullmatch(r'\d{4}-\d{2}-\d{2}: (?:Whole day|Morning|Afternoon|Evening) · [^\n]+ is full \(\d+ allowed\)\. [\s\S]*',message)):
        return message
    return None


def can_retry_blackout(db,change):
    return bool(blackout_failure(db,change) and not db.scalar(select(Audit.id).where(
        Audit.change_id==change.id,Audit.event.in_(['operation_started','write_uncertain']))))


def blackout_override_active(db,user,change):
    if not change.before.get('blackout_override'): return False
    if not can_override_blackout(db,user,change):
        raise HTTPException(403,'Blackout override permission changed before processing.')
    return True


def interval(proposed):
    return parse(proposed['start']),parse(proposed['end'])


def overlaps(a,b,c,d): return a<d and b>c


def parse_form(form):
    zone=ZoneInfo(settings().business_timezone)
    try:
        first=date.fromisoformat(str(form.get('first','')));last=date.fromisoformat(str(form.get('last') or first.isoformat()))
        if first<local_today()+timedelta(days=14): raise ValueError('Time off requires at least 14 days’ notice.')
        if last<first or (last-first).days>30: raise ValueError('Choose a date range of up to 31 days.')
        full=form.get('full_day')=='on'
        if full:
            start=datetime.combine(first,time(),zone);end=datetime.combine(last+timedelta(days=1),time(),zone)
        else:
            if last!=first: raise ValueError('For partial days, select the same start and end date.')
            start=datetime.combine(first,time.fromisoformat(str(form.get('from',''))),zone)
            end=datetime.combine(first,time.fromisoformat(str(form.get('to',''))),zone)
            if start>=end: raise ValueError('End time must be after start time.')
        reason=str(form.get('reason','')).strip()
        if not reason or len(reason)>2000: raise ValueError('Enter a reason of up to 2,000 characters.')
    except (ValueError,TypeError) as exc:
        raise HTTPException(422,str(exc) or 'Check the requested dates and hours.') from None
    return {'start':start.isoformat(),'end':end.isoformat(),'full_day':full},reason


def closing_hour(day):
    return 23 if day.weekday() in (4,5) else 22


def blackout_label(blackout):
    label=PERIODS[blackout.period][2]
    return label.replace('close',f'{closing_hour(blackout.day)-12} PM')


def blackout_interval(blackout):
    zone=ZoneInfo(settings().business_timezone)
    begin,finish,_=PERIODS[blackout.period]
    if blackout.period in ('all_day','evening'): finish=closing_hour(blackout.day)
    a=datetime.combine(blackout.day,time(begin),zone)
    return a,a.replace(hour=finish)


def wiw_groups(people,api,blackout,external,cache):
    """Count full-operating-day unavailability plus overlapping approved time off."""
    a,b=blackout_interval(blackout)
    opening=a.replace(hour=5);closing=a.replace(hour=closing_hour(blackout.day))
    wid={p.wiw_user_id:p.id for p in people};unavailable=set()
    from .availability_preview import preview
    for person in people:
        key=(person.id,blackout.day)
        if key not in cache:
            event_key=('events',person.id)
            if event_key not in cache:
                if api is None: raise WIWError('Stand roster changed. Refresh the counts.')
                first,last=cache.get('range',(a.replace(hour=0),a.replace(hour=0)+timedelta(days=1)))
                cache[event_key]=api.read(person.wiw_user_id,first.isoformat(),last.isoformat())['availabilityevents']
            events=cache[event_key]
            cache[key]=preview(events,blackout.day)[0]['windows']
        # Preview windows are percentages of the 18-hour working period.
        available=0
        for win in cache[key]:
            lo=opening+timedelta(seconds=win['top']*648)
            hi=lo+timedelta(seconds=win['height']*648)
            available+=max(0,(min(closing,hi)-max(opening,lo)).total_seconds())
        if available<=0.01: unavailable.add(person.id)
    approved=set()
    for item in external:
        if item['user_id'] not in wid or item.get('user_status',item.get('status'))!=2: continue
        try:
            lo,hi=parse(item['start_time']),parse(item['end_time'])
            if lo.tzinfo is None or hi.tzinfo is None or hi<=lo: raise ValueError()
            if overlaps(a,b,lo,hi): approved.add(wid[item['user_id']])
        except (KeyError,ValueError,TypeError): raise WIWError('Could not verify existing time-off dates.') from None
    return unavailable,approved


def reservations(db,ids):
    for change in db.execute(select(Change.employee_id,Change.proposed,Change.dry_run,
            Change.before['wiw_decision'].as_integer().label('decision')).where(
            Change.action=='time_off',Change.employee_id.in_(ids),Change.status.in_(RESERVED))):
        if change.decision in (1,4): continue
        if change.dry_run is not None and change.dry_run!=settings().dry_run: continue
        yield change.employee_id,interval(change.proposed)


def absence_groups(db,api,blackout,external,cache):
    people=db.execute(select(User.id,User.wiw_user_id).where(
        User.active.is_(True),User.location==blackout.location)).all()
    unavailable,approved=wiw_groups(people,api,blackout,external,cache)
    a,b=blackout_interval(blackout)
    approved.update(uid for uid,period in reservations(db,[p.id for p in people]) if overlaps(a,b,*period))
    return unavailable,approved


def blocked_people(db,api,blackout,external,cache):
    unavailable,approved=absence_groups(db,api,blackout,external,cache)
    return unavailable | approved,*blackout_interval(blackout)


def capacity(db,api,user,proposed,exclude=None):
    start,end=interval(proposed)
    blackouts=list(db.scalars(select(Blackout).where(Blackout.location==user.location,
        Blackout.day>=start.date(),Blackout.day<=end.date()).order_by(Blackout.day,Blackout.period)))
    blackouts=[row for row in blackouts if overlaps(start,end,*blackout_interval(row))]
    external=read_requests(api,start.date(),end.date()) if blackouts else []
    cache={'range':(start.replace(hour=0,minute=0,second=0,microsecond=0),
                      end.replace(hour=0,minute=0,second=0,microsecond=0)+timedelta(days=1))};result=[]
    if blackouts:
        # Only network reads run concurrently; the transaction/session stays on one thread.
        people=list(db.scalars(select(User).where(User.active.is_(True),User.location==user.location)))
        first,last=cache['range']
        def read_person(person):
            return person.id,api.read(person.wiw_user_id,first.isoformat(),last.isoformat())['availabilityevents']
        with ThreadPoolExecutor(max_workers=4) as pool:
            for person_id,events in pool.map(read_person,people):
                cache[('events',person_id)]=events
    for row in blackouts:
        people,a,b=blocked_people(db,api,row,external,cache)
        if not overlaps(start,end,a,b): continue
        # A person already unavailable still cannot submit once the cap is full.
        # Worker recheck excludes its own reservation, but retains normal WIW absence.
        if exclude:
            others=db.scalars(select(Change).where(Change.action=='time_off',Change.employee_id==user.id,
                Change.id!=exclude,Change.status.in_(RESERVED))).all()
            people.discard(user.id)
            # Capacity is assessed for adding this person, counted only once.
            if any(overlaps(a,b,*interval(c.proposed)) for c in others): people.add(user.id)
        full=len(people)>=row.maximum if not exclude else len(people|{user.id})>row.maximum
        result.append({'day':row.day,'period':blackout_label(row),'count':len(people),
                       'maximum':row.maximum,'explanation':row.explanation,'full':full})
    return result


def interactive_api():
    api=WIW()
    api.deadline=monotonic()+25
    return api


def check_capacity(db,api,user,proposed,exclude=None):
    rows=capacity(db,api,user,proposed,exclude)
    blocked=[r for r in rows if r['full']]
    if blocked:
        r=blocked[0]
        raise BlackoutFull(409,f"{r['day']}: {r['period']} is full ({r['maximum']} allowed). {r['explanation']}")
    return rows


def blackout_request_counts(db,blackouts):
    """Portal request totals are distinct from people consuming blackout capacity."""
    locations={row.location for row in blackouts}
    changes=db.scalars(select(Change).join(User,User.id==Change.employee_id).where(
        Change.action=='time_off',Change.status!='withdrawn',Change.location.in_(locations),User.active.is_(True),
        User.location==Change.location,
        ~select(Audit.id).where(Audit.change_id==Change.id,Audit.event=='employee_archived').exists()
    )).all() if locations else []
    counts={}
    for row in blackouts:
        start,end=blackout_interval(row)
        matching=[change for change in changes if change.location==row.location
                  and (change.dry_run is None or change.dry_run==settings().dry_run)
                  and overlaps(start,end,*interval(change.proposed))]
        counts[row.id]={'requests':len(matching),
                        'approved':sum(change.status in RESERVED for change in matching)}
    return counts


@router.get('/time-off/blackouts/counts')
def blackout_people_counts(request:Request,location:str,db=Depends(get_db)):
    from .blackout_snapshot import snapshot, REPORT_DAYS
    from fastapi.responses import JSONResponse
    user=actor_for(request,db,management=True)
    if location not in blackout_stands(db,user):
        raise HTTPException(403,'You cannot view this stand.')
    rows=db.scalars(select(Blackout).where(Blackout.location==location,
        Blackout.day>=local_today()).order_by(Blackout.day)).all()
    if not rows: return {}
    totals=local_counts(db,rows)
    if all(v['verified'] for v in totals.values()):
        return totals
    missing=[row for row in rows if not totals[row.id]['verified']]
    ready={key:value for key,value in totals.items() if value['verified']}
    # Let the shared worker populate long ranges. Don't start a second
    # year-long report for each manager opening a stand during warmup.
    if (missing[-1].day-missing[0].day).days >= REPORT_DAYS:
        return JSONResponse(ready,status_code=202)
    people=db.execute(select(User.id,User.wiw_user_id)
        .where(User.active.is_(True),User.location==location).order_by(User.id)).all()
    try:
        data=snapshot(location,tuple(map(tuple,people)),missing[0].day,missing[-1].day)
        if data is None: return JSONResponse(ready,status_code=202)
        external,events=data
        cache=dict(events)
        counts=ready
        bookings=list(reservations(db,[p.id for p in people]))
        for row in missing:
            unavailable,approved=wiw_groups(people,None,row,external,cache)
            a,b=blackout_interval(row)
            approved.update(uid for uid,period in bookings if overlaps(a,b,*period))
            counts[row.id]={'used':len(unavailable | approved),'maximum':row.maximum,
                            'unavailable':len(unavailable),'approved':len(approved),
                            'both':len(unavailable & approved)}
        return counts
    except (WIWError,ValueError,KeyError,TypeError):
        raise HTTPException(503,'Could not verify blackout counts. Try again shortly.') from None


@router.get('/time-off')
def index(request:Request,db=Depends(get_db)):
    from .main import page
    user=actor_for(request,db,management=True);locations=stands(db,user)
    manage_locations=blackout_stands(db,user)
    rows=db.scalars(select(Change).where(Change.action=='time_off',Change.status!='withdrawn',
        or_(Change.employee_id==user.id,Change.location.in_(locations),is_brenda(user),user.active and user.role=='admin'),
        ~select(Audit.id).where(Audit.change_id==Change.id,Audit.event=='employee_archived').exists()
        ).order_by(Change.created.desc(),Change.id.desc())).all()
    people={p.id:p for p in db.scalars(select(User).where(User.id.in_({c.employee_id for c in rows})))}
    rows=[c for c in rows if can_view(db,user,c,locations)]
    names={p.id:p.name for p in people.values()}
    manager_rows=[c for c in rows if requires_brenda(people[c.employee_id])]
    employee_rows=[c for c in rows if not requires_brenda(people[c.employee_id])]
    blackouts=db.scalars(select(Blackout).where(Blackout.location.in_(manage_locations),
                       Blackout.day>=local_today()).order_by(Blackout.day,Blackout.location,Blackout.period)).all() if manage_locations else []
    blackout_counts=blackout_request_counts(db,blackouts)
    personal_access=enabled(db,user)
    own=[] if not personal_access else db.scalars(select(Blackout).where(
        Blackout.location==user.location,Blackout.day>=local_today()+timedelta(days=14)
    ).order_by(Blackout.day)).all()
    totals=local_counts(db,list({r.id:r for r in [*blackouts,*own]}.values()))
    full_dates=[]
    for row in own:
        if totals[row.id]['used']>=row.maximum:
            lo,hi=blackout_interval(row)
            full_dates.append(dict(day=row.day.isoformat(),start=lo.strftime('%H:%M'),
                end=hi.strftime('%H:%M'),message=full_message(row)))
    if not personal_access: rows=[]
    return page(request,'time_off.html',user=user,full_dates=full_dates,totals=totals,rows=rows,names=names,blackouts=blackouts,
        brenda_view=is_brenda(user),manager_rows=manager_rows,employee_rows=employee_rows,
        can_manage_all_blackouts=can_manage_all_blackouts(db,user),personal_access=personal_access,locations=locations,manage_locations=manage_locations,periods=PERIODS,blackout_label=blackout_label,blackout_counts=blackout_counts,earliest=local_today()+timedelta(days=14),
        processing=any(c.status in ('submission_check','queued','preparing','applying','withdrawal_queued') for c in rows))


@router.post('/time-off')
async def submit(request:Request,db=Depends(get_db)):
    form=await request.form(max_fields=12)
    return await run_in_threadpool(submit_checked,request,db,form)


def full_message(row):
    return (f"The blackout limit has been reached for {row.day.strftime('%b %d, %Y')}. "
            f"You can't request time off during these hours. {row.explanation}")


def submit_checked(request,db,form):
    user=actor_for(request,db);csrf(request,form.get('csrf'))
    proposed,reason=parse_form(form)
    # Only lock this employee for duplicate prevention. A running approval may
    # hold the settings lock during WIW reads; submission must not wait for it.
    db.refresh(user)
    if not enabled(db,user): raise HTTPException(403,'Time off is not enabled.')
    user=db.scalar(select(User).where(User.id==user.id).with_for_update())
    a,b=interval(proposed)
    for other in db.scalars(select(Change).where(Change.employee_id==user.id,Change.action=='time_off',
                            Change.status.in_(('pending','submission_check','withdrawal_queued')+RESERVED))):
        if overlaps(a,b,*interval(other.proposed)): raise HTTPException(409,'You already have a request covering these hours.')
    # Use the shared report plus current reservations. Missing data never
    # blocks the HTTP request on WIW. The worker still checks before review.
    blackouts=list(db.scalars(select(Blackout).where(Blackout.location==user.location,
        Blackout.day>=a.date(),Blackout.day<=b.date())))
    blackouts=[row for row in blackouts if overlaps(a,b,*blackout_interval(row))]
    totals=local_counts(db,blackouts)
    for row in blackouts:
        if totals[row.id]['used']>=row.maximum:
            raise BlackoutFull(409,full_message(row))
    change=Change(employee_id=user.id,location=user.location,secondary_location=user.secondary_location,
        wiw_user_id=user.wiw_user_id,action='time_off',proposed=proposed,before={},
        status='submission_check' if blackouts else 'pending',
        read_start=proposed['start'],read_end=proposed['end'],employee_note=reason)
    db.add(change);db.flush();audit(db,change,user,'submission_saved' if blackouts else 'submitted',{})
    db.commit();return RedirectResponse('/time-off',303)


@router.get('/time-off/{change_id:int}')
def detail(request:Request,change_id:int,db=Depends(get_db)):
    from .main import page
    user=actor_for(request,db);change=db.get(Change,change_id)
    if (not change or change.action!='time_off' or
        db.scalar(select(Audit.id).where(Audit.change_id==change_id,Audit.event=='employee_archived')) or
        not can_view(db,user,change)):
        raise HTTPException(404,'Request not found.')
    history=db.scalars(select(Audit).where(Audit.change_id==change.id).order_by(Audit.id)).all() if user.role=='admin' else []
    return page(request,'time_off_detail.html',user=user,change=change,employee=db.get(User,change.employee_id),
                review=can_review(db,user,change),history=history,blackout_error=blackout_failure(db,change),
                blackout_override=can_override_blackout(db,user,change) and
                    (change.status=='pending' or can_retry_blackout(db,change)))


@router.post('/time-off/{change_id:int}/withdraw')
async def withdraw_time_off(request:Request,change_id:int,db=Depends(get_db)):
    user=actor_for(request,db)
    form=await request.form(max_fields=2)
    from .request_withdrawal import withdraw
    return await run_in_threadpool(withdraw,request,db,user,change_id,form,time_off=True)

@router.post('/time-off/{change_id:int}/decision')
async def decision(request:Request,change_id:int,db=Depends(get_db)):
    form=await request.form(max_fields=5)
    return await run_in_threadpool(decision_checked,request,change_id,db,form)


def lock_stand(db, location, *, wait=True):
    """Serialize capacity decisions for this stand until commit or rollback."""
    from sqlalchemy import text
    if db.get_bind().dialect.name != 'postgresql':
        return True
    function = 'pg_advisory_xact_lock' if wait else 'pg_try_advisory_xact_lock'
    result = db.scalar(text(f'SELECT {function}(7712, hashtext(:location))'), {'location': location})
    return wait or result


def lock_request(db, change_id):
    # Configuration edits still take an exclusive lock. Other stands can proceed.
    db.scalar(select(TimeOffSettings).where(TimeOffSettings.id==1)
              .with_for_update(read=True).execution_options(populate_existing=True))
    location = db.scalar(select(Change.location).where(Change.id==change_id))
    if location is None:
        return None
    lock_stand(db, location)
    return db.scalar(select(Change).where(Change.id==change_id, Change.location==location)
                     .with_for_update().execution_options(populate_existing=True))


def decision_checked(request,change_id,db,form):
    user=actor_for(request,db);csrf(request,form.get('csrf'))
    change=lock_request(db,change_id)
    db.refresh(user)
    if not enabled(db,user) or not change or change.action!='time_off' or not can_review(db,user,change):
        raise HTTPException(403,'You cannot decide this request.')
    override=form.get('decision')=='approve_override'
    if override and not can_override_blackout(db,user,change):
        raise HTTPException(403,'You cannot override blackouts for this request.')
    if change.status!='pending' and not (override and can_retry_blackout(db,change)):
        return RedirectResponse('/time-off',303)
    person=db.get(User,change.employee_id)
    if not person.active or person.location!=change.location or person.wiw_user_id!=change.wiw_user_id:
        raise HTTPException(409,'Employee access or primary stand changed.')
    action=form.get('decision');note=str(form.get('note','')).strip()
    if action not in ('approve','reject','approve_override') or len(note)>2000: raise HTTPException(422,'Choose approve or decline.')
    change.manager_id=user.id;change.manager_note=note
    from .time_off_import import imported
    if action=='reject' and imported(change):
        change.before={**change.before,'wiw_decision':4}
        change.status='queued';change.dry_run=settings().dry_run
        audit(db,change,user,'decline_queued',{'note':note})
    elif action=='reject':
        change.status='rejected';audit(db,change,user,'rejected',{'note':note})
    else:
        if interval(change.proposed)[0].date()<=local_today(): raise HTTPException(409,'The requested date has passed.')
        if override:
            change.before={**change.before,'blackout_override':True}
            audit(db,change,user,'blackout_overridden',{'previous_block':blackout_failure(db,change),'note':note})
        try:
            if not override: check_capacity(db,interactive_api(),person,change.proposed)
        except WIWError as exc:
            if exc.reason!='timeout': raise
            # Only reads have occurred. The worker repeats this check before any
            # WIW write, including for requests imported from WIW.
            audit(db,change,user,'capacity_check_deferred',{'reason':'timeout'})
        change.status='queued';change.dry_run=settings().dry_run
        audit(db,change,user,'approval_queued',{'note':note})
    db.commit();return RedirectResponse('/time-off',303)


@router.post('/time-off/blackouts')
async def save_blackout(request:Request,db=Depends(get_db)):
    form=await request.form(max_fields=100)
    return await run_in_threadpool(save_blackout_checked,request,db,form)


def save_blackout_checked(request,db,form):
    user=actor_for(request,db,management=True);csrf(request,form.get('csrf'))
    feature(db,True);db.refresh(user)
    period=str(form.get('period','all_day'))
    allowed=blackout_stands(db,user)
    if form.get('all_stands')=='on':
        if not can_manage_all_blackouts(db,user): raise HTTPException(403,'You must manage every stand to choose all stands.')
        selected=allowed
    else:
        selected=sorted(set(str(value) for value in form.getlist('locations'))) or [str(form.get('location',''))]
    if not blackout_enabled(db,user) or not selected or any(location not in allowed for location in selected):
        raise HTTPException(403,'Choose a stand you manage.')
    try:
        day=date.fromisoformat(str(form.get('day','')));maximum=int(str(form.get('maximum','')))
        closing=closing_hour(day);explanation=str(form.get('explanation','')).strip()
        if day<local_today() or period != 'all_day' or not 0<=maximum<=1000 or closing not in (22,23): raise ValueError()
        if not explanation or len(explanation)>500: raise ValueError()
    except ValueError: raise HTTPException(422,'Blackouts must cover the whole day. Choose a date, limit, and explanation (up to 500 characters).') from None
    for location in selected:
        row=db.scalar(select(Blackout).where(Blackout.location==location,Blackout.day==day,Blackout.period==period))
        if form.get('remove')=='yes':
            if row: db.delete(row)
        else:
            if row is None: row=Blackout(location=location,day=day,period=period);db.add(row)
            row.maximum=maximum;row.explanation=explanation;row.evening_end=closing
        db.add(AdminAudit(actor_id=user.id,target_id=user.id,details={'event':'time_off_blackout',
            'location':location,'day':day.isoformat(),'period':period,'maximum':maximum,'remove':form.get('remove')=='yes'}))
    db.commit();return RedirectResponse('/time-off',303)


@router.post('/time-off/blackouts/{blackout_id:int}')
async def edit_blackout(request:Request,blackout_id:int,db=Depends(get_db)):
    form=await request.form(max_fields=8)
    return await run_in_threadpool(edit_blackout_checked,request,blackout_id,db,form)


def edit_blackout_checked(request,blackout_id,db,form):
    user=actor_for(request,db,management=True);csrf(request,form.get('csrf'))
    feature(db,True);db.refresh(user)
    row=db.scalar(select(Blackout).where(Blackout.id==blackout_id).with_for_update())
    if not blackout_enabled(db,user) or not row or row.location not in blackout_stands(db,user):
        raise HTTPException(403,'Choose a blackout for a stand you manage.')
    before={'location':row.location,'day':row.day.isoformat(),'period':row.period,
            'maximum':row.maximum,'explanation':row.explanation}
    action=str(form.get('action',''))
    if action=='delete':
        db.delete(row)
        after=None
    elif action=='edit':
        try:
            day=date.fromisoformat(str(form.get('day','')))
            maximum=int(str(form.get('maximum','')))
            period=str(form.get('period','all_day'))
            explanation=str(form.get('explanation','')).strip()
            if day<local_today() or period != 'all_day' or not 0<=maximum<=1000:
                raise ValueError()
            if not explanation or len(explanation)>500: raise ValueError()
        except ValueError:
            raise HTTPException(422,'Blackouts must cover the whole day. Choose a date, limit, and explanation (up to 500 characters).') from None
        conflict=db.scalar(select(Blackout.id).where(Blackout.location==row.location,
            Blackout.day==day,Blackout.period==period,Blackout.id!=row.id))
        if conflict:
            raise HTTPException(409,'A blackout already exists for this stand and date. Edit that blackout instead.')
        row.day=day;row.period=period;row.maximum=maximum
        row.explanation=explanation;row.evening_end=closing_hour(day)
        after={'location':row.location,'day':day.isoformat(),'period':period,
               'maximum':maximum,'explanation':explanation}
    else:
        raise HTTPException(422,'Choose save changes or delete.')
    db.add(AdminAudit(actor_id=user.id,target_id=user.id,details={
        'event':'time_off_blackout','blackout_id':blackout_id,'action':action,
        'before':before,'after':after}))
    db.commit()
    return RedirectResponse('/time-off',303)


@router.post('/admin/time-off')
async def access(request:Request,db=Depends(get_db)):
    form=await request.form(max_fields=5)
    return await run_in_threadpool(access_checked,request,db,form)


def access_checked(request,db,form):
    from .admin import require_admin
    user=require_admin(request,db);csrf(request,form.get('csrf'))
    state=feature(db,True)
    db.refresh(user)
    if not user.active or user.role!='admin': raise HTTPException(403,'Administrator access is required.')
    if not state: raise HTTPException(503,'Run the time-off database migration first.')
    state.enabled=form.get('enabled')=='on';state.everyone=form.get('everyone')=='on'
    db.add(AdminAudit(actor_id=user.id,target_id=user.id,details={'event':'time_off_access',
        'enabled':state.enabled,'everyone':state.everyone}))
    db.commit();return RedirectResponse('/admin',303)


def process_time_off(factory=SessionLocal,api_factory=WIW):
    with factory() as db:
        state=db.scalar(select(TimeOffSettings).where(TimeOffSettings.id==1)
                        .with_for_update(read=True,skip_locked=True))
        if not state or not state.enabled: return 0
        queued=select(Change).where(Change.action=='time_off',Change.status.in_(('queued','withdrawal_queued')))
        change=None
        candidates=db.execute(queued.with_only_columns(Change.id,Change.location).order_by(Change.id)).all()
        for ident,location in candidates:
            if not lock_stand(db,location,wait=False):
                continue
            change=db.scalar(queued.where(Change.id==ident,Change.location==location).with_for_update(skip_locked=True))
            if change: break
        if not change: return 0
        claimed_status=change.status
        actor=db.get(User,change.manager_id);person=db.get(User,change.employee_id)
        try:
            from .time_off_import import imported
            withdrawing=change.status=='withdrawal_queued'
            if withdrawing:
                permitted=bool(actor and actor.id==change.employee_id and imported(change)
                               and change.before.get('wiw_decision')==1)
            else:
                permitted=bool(actor and can_review(db,actor,change))
            if not actor or not enabled(db,actor) or not permitted:
                raise HTTPException(403,'Manager access changed before processing.')
            if (not person.active or person.location!=change.location or person.wiw_user_id!=change.wiw_user_id
                or change.dry_run!=settings().dry_run): raise HTTPException(409,'Employee mapping or mode changed.')
            api=api_factory()
            from .time_off_import import imported, process_imported
            if imported(change):
                process_imported(db,actor,change,api)
                return 1
            if not blackout_override_active(db,actor,change):
                check_capacity(db,api,person,change.proposed,exclude=change.id)
            a,b=interval(change.proposed)
            if a.date()<=local_today(): raise HTTPException(409,'The requested date has passed.')
            if change.dry_run:
                change.status='approved_dry_run';audit(db,change,actor,'approved',{});db.commit();return 1
            if settings().wiw_mode!='live': raise HTTPException(409,'Live WIW mode is required.')
            payload={'user_id':change.wiw_user_id,'account_id':settings().wiw_account_id,
                'start_time':a.isoformat(),'end_time':(b-timedelta(seconds=1) if change.proposed['full_day'] else b).isoformat(),
                'type_id':unpaid_type(api),'paid':False,'status':2,'user_status':2}
            change.status='applying';audit(db,change,actor,'operation_started',{'payload':payload})
            db.commit() # Durable reservation; a crashed worker must not repeat this POST.
            response=api.call('POST','/2/requests',payload=payload)
            record=verify(response.get('request'),payload)
            audit(db,change,actor,'time_off_created',{'id':record['id']});db.commit()
            current=api.call('GET',f"/2/requests/{record['id']}").get('request')
            verify(current,payload)
            if current['id']!=record['id']:
                raise WIWError('WIW returned a different time-off record during verification.')
            change.event_id=record['id'];change.status='applied'
            audit(db,change,actor,'approved',{});audit(db,change,actor,'applied',{'id':record['id']});db.commit()
        except Exception as exc:
            # Another lane may claim a queued request immediately after rollback.
            # Never overwrite that lane's durable write claim or completed result.
            uncertain=db.is_active and change.status=='applying'
            db.rollback()
            db.refresh(change, with_for_update=True)
            if change.status != ('applying' if uncertain else claimed_status):
                return 1
            change.status='needs_reconciliation' if uncertain else 'approval_failed'
            message=str(exc.detail) if isinstance(exc,HTTPException) else str(exc) if isinstance(exc,WIWError) else 'Time off could not be verified. Administrator review is required.'
            audit(db,change,actor,'write_uncertain' if uncertain else 'approval_failed',{'message':message,**({'reason':'blackout_full'} if isinstance(exc,BlackoutFull) else {})})
            db.commit()
        return 1
