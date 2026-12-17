"""Read-only WIW monitor. Never changes shifts or notifies monitored employees.

Contract: official external/monolith/docs-master.json (2026-11-27).
Snapshot diffs plus shift history catch changes reverted between checks.
History is bounded by WIW retention; see docs/shift-watch.md for coverage limits.
"""
import argparse
import hashlib
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from dateutil.parser import parse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from .config import settings
from .db import SessionLocal
from .models import ShiftWatchState, ShiftWatchAlert, now
from .wiw import WIW, WIWError

RECIPIENTS=('brayden@rva7brew.com','brenda@rva7brew.com')
ROLES={1,2,5}  # Admin, manager, supervisor. Employee is 3, NOT a numeric threshold.
ZONE=ZoneInfo('America/New_York')
FIELDS=('id','account_id','user_id','location_id','position_id','site_id','start_time',
        'end_time','break_time','breaks','notes','color','published','is_open',
        'linked_users','shiftchain_key','requires_openshift_approval','is_shared','is_trimmed','updated_at')
logger=logging.getLogger(__name__)


class WatchError(Exception):
    """Only fixed diagnostic codes; no upstream payloads or secrets."""


def utc(value):
    result=parse(value) if isinstance(value,str) else value
    if not isinstance(result,datetime): raise WatchError('invalid_timestamp')
    # SQLite strips timezone from persisted DateTime values.
    return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result.astimezone(timezone.utc)


def api_time(value):
    try:
        result=parse(value)
        if result.tzinfo is None: raise ValueError()
        return result.astimezone(timezone.utc)
    except (ValueError,TypeError,OverflowError): raise WatchError('invalid_api_timestamp') from None


def slot(at):
    local=utc(at).astimezone(ZONE)
    return f'{local.date().isoformat()}T{local.hour//6*6:02d}'


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def name(user):
    return ' '.join(str(user.get(k) or '').strip() for k in ('first_name','last_name')).strip()


def identity(row,account):
    if (not isinstance(row,dict) or type(row.get('id')) is not int or row['id']<=0
        or row.get('account_id')!=account): raise WatchError('unexpected_account_or_record')


def shift_record(row,account):
    identity(row,account)
    if type(row.get('published')) is not bool or type(row.get('user_id')) is not int:
        raise WatchError('invalid_shift_identity')
    if api_time(row.get('end_time'))<=api_time(row.get('start_time')):
        raise WatchError('invalid_shift_times')
    api_time(row.get('updated_at'))
    return {key:row.get(key) for key in FIELDS}


def collection(result,key):
    rows=result.get(key)
    if not isinstance(rows,list): raise WatchError('invalid_'+key+'_collection')
    return rows


class Source:
    def __init__(self,api=None):
        self.api=api or WIW()
        self.account=settings().wiw_account_id
        self.history_records={}
        self.missing_history=[]

    def roster(self):
        result=self.api.call('GET','/2/users',params={'show_deleted':'true','show_pending':'true'})
        if result.get('more'): raise WatchError('incomplete_roster')
        users={}
        for row in collection(result,'users'):
            identity(row,self.account)
            if row.get('role') not in (1,2,3,5): raise WatchError('unknown_wiw_role')
            users[str(row['id'])]={'id':row['id'],'name':name(row),'role':row['role']}
        jasons=[u for u in users.values() if u['name'].casefold()=='jason deschon']
        if len(jasons)!=1: raise WatchError('jason_deschon_identity_needs_review')
        return users,jasons[0]['id']

    def shifts(self,start,end):
        rows={};deleted=set();cursor=start
        while cursor<end:
            boundary=min(cursor+timedelta(days=7),end)
            result=self.api.call('GET','/2/shifts',params={
                'start':cursor.isoformat(),'end':boundary.isoformat(),'unpublished':'true',
                'all_locations':'true','include_open':'true','include_allopen':'true',
                'deleted':'true','limit':10000})
            batch=collection(result,'shifts')
            if result.get('more') or len(batch)>=10000: raise WatchError('shift_query_truncated')
            for row in batch:
                record=shift_record(row,self.account)
                rows[str(record['id'])]=record
            ids=result.get('deleted_ids',[])
            if not isinstance(ids,list) or any(type(i) is not int or i<=0 for i in ids):
                raise WatchError('invalid_deleted_ids')
            deleted.update(ids);cursor=boundary
        return rows,deleted

    def history(self,ident):
        try:
            result=self.api.call('GET',f'/2/shifts/{ident}/history',params={'include_deleted':'true'})
        except WIWError as exc:
            if exc.http_status!=404: raise
            self.missing_history.append(ident)
            logger.warning('Shift history unavailable for shift %s',ident)
            return []
        current=result.get('shift')
        if current is not None:
            identity(current,self.account)
            if current['id']!=ident: raise WatchError('wrong_shift_history')
            self.history_records[str(ident)]=shift_record(current,self.account)
        history=collection(result,'history')
        for event in history:
            if not isinstance(event,dict) or not isinstance(event.get('type'),str):
                raise WatchError('invalid_history_event')
            attrs=event.get('attributes')
            if not isinstance(attrs,dict): raise WatchError('invalid_history_attributes')
            if event['type']!='current': api_time(attrs.get('at'))
        return history

    def swaps(self):
        rows={};shifts={};seen=set()
        for page in range(1,1001):
            result=self.api.call('GET','/2/swaps',params={
                'open_only':'false','page':page,'limit':200,'status':'0,1,2,3,4,5'})
            batch=collection(result,'swaps')
            if type(result.get('more')) is not bool: raise WatchError('missing_swap_pagination')
            signature=tuple(row.get('id') for row in batch)
            if signature and signature in seen: raise WatchError('repeated_swap_page')
            seen.add(signature)
            for row in batch:
                identity(row,self.account)
                api_time(row.get('created_at'))
                if row.get('type') not in (1,2,3) or type(row.get('shift_id')) is not int:
                    raise WatchError('invalid_swap')
                rows[str(row['id'])]={k:row.get(k) for k in (
                    'id','type','shift_id','user_id','creator_id','created_at','accepted_id','status','statuses')}
            for row in result.get('shifts',[]): shifts[str(row['id'])]=shift_record(row,self.account)
            if not result['more']: return rows,shifts
            if not batch: raise WatchError('empty_swap_page')
        raise WatchError('swap_pagination_limit')


def qualify(user_id,users,jason):
    # An unresolved historical assignee could have been a supervisor.
    if user_id == -2: return True
    user=users.get(str(user_id))
    return bool(user and (user['role'] in ROLES or user_id==jason))


def resolve_user(label,users):
    if not label: return 0
    matching=[u for u in users.values() if u['name'].casefold()==str(label).casefold()]
    matches=[u['id'] for u in matching]
    # WIW represents an unassigned shift with this label in assignment history.
    if not matches and str(label).casefold()=='open shift': return 0
    # Duplicate employee names need no identity guess when neither can qualify.
    if len(matching)>1 and all(u['role']==3 and u['name'].casefold()!='jason deschon' for u in matching): return -1
    if len(matches)!=1: return -2
    return matches[0]


def events_after(history,since):
    return sorted([e for e in history if e['type']!='current' and api_time(e['attributes']['at'])>since],
                  key=lambda e:api_time(e['attributes']['at']))


def replay(history,before,users,jason,since,until):
    """Replay assignment and publication before each event; actor need not be assignee."""
    uid=before.get('user_id',0) if before else 0
    published=bool(before and before.get('published'))
    changes=[]
    # A newly discovered shift needs its older creation/publication history too.
    replay_since=since if before else datetime.min.replace(tzinfo=timezone.utc)
    for event in events_after(history,replay_since):
        attrs=event['attributes'];at=api_time(attrs['at'])
        if at>until: continue
        kind=event['type']
        old_qualifies=published and qualify(uid,users,jason)
        if kind in ('created','reassigned','taken','accepted','released'):
            if 'user' not in attrs: raise WatchError('missing_history_assignee')
            uid=resolve_user(attrs['user'],users)
        if kind=='published': published=True
        if kind in ('unpublished','deleted'): published=False
        # Initial creation/publication and shift acknowledgments are not schedule edits.
        if at>since and kind not in ('created','published','confirmed') and (
            old_qualifies or (published and qualify(uid,users,jason))): changes.append(event)
    return changes,uid,published


def summary(ident,before,after,changes,users):
    row=after or before
    old_name=users.get(str((before or {}).get('user_id')),{}).get('name','Open shift')
    new_name=users.get(str((after or {}).get('user_id')),{}).get('name','Deleted shift' if not after else 'Open shift')
    lines=[f'Shift ID: {ident}',f'Assigned before: {old_name}',f'Assigned now: {new_name}']
    for label,key in [('Start','start_time'),('End','end_time')]:
        for prefix,value in [('Before',before),('Now',after)]:
            if value: lines.append(f'{prefix} {label.lower()}: '+api_time(value[key]).astimezone(ZONE).strftime('%b %d, %Y %I:%M %p %Z'))
    lines.append(f'Stand ID: {row.get("location_id")}')
    for event in changes:
        attrs=event['attributes']
        lines.append(f'{event["type"].replace("_"," ")}: {attrs.get("actor") or "Actor not supplied"} at '+
                     api_time(attrs['at']).astimezone(ZONE).strftime('%b %d, %Y %I:%M %p %Z'))
    if before and after:
        changed=[k for k in FIELDS if k not in ('updated_at','id','account_id') and before.get(k)!=after.get(k)]
        if changed: lines.append('Changed fields: '+', '.join(changed))
    lines.append('Detected by the scheduled read-only WIW monitor. No shifts were changed by this tool.')
    return '\n'.join(lines)


def uncertainty_notice(history, users):
    if any(e['type'] in ('created','reassigned','taken','accepted','released') and
           'user' in e['attributes'] and resolve_user(e['attributes']['user'],users)==-2 for e in history):
        return '\nAssignee identity or role is uncertain; review this alert in When I Work.'
    return ''


def collect(source,previous,at):
    users,jason=source.roster()
    start=at-timedelta(days=89);end=at+timedelta(days=settings().shift_watch_future_days)
    shifts,deleted=source.shifts(start,end)
    swaps,swap_shifts=source.swaps()
    old_shifts=previous.get('shifts',{})
    baseline=previous.get('checked_at')
    alerts=[];histories={}; deferred={}
    if baseline:
        since=api_time(baseline)
        if at-since>timedelta(days=89): raise WatchError('history_retention_gap_needs_review')
        for ident in set(shifts)|set(old_shifts)|{str(i) for i in deleted}:
            before=old_shifts.get(ident);after=shifts.get(ident)
            if not before and not after and int(ident) in previous.get('deleted',[]): continue
            if before==after and int(ident) not in deleted and ident not in previous.get('deferred_since',{}): continue
            # Retired shifts outside our history window aren't inferred to be deleted.
            if before and not after and int(ident) not in deleted:
                if not start<=api_time(before['start_time'])<end: continue
                raise WatchError('shift_missing_without_delete_evidence')
            history=source.history(int(ident));histories[ident]=history
            # Retain the prior state and its own cursor for a shift changed while
            # scanning; other shifts can advance without losing its history.
            if (after and api_time(after['updated_at'])>at) or any(
                api_time(e['attributes']['at'])>at for e in history if e['type']!='current'):
                deferred[ident]=previous.get('deferred_since',{}).get(ident,baseline)
                if before: shifts[ident]=before
                else: shifts.pop(ident,None)
                if int(ident) in previous.get('deleted',[]): deleted.add(int(ident))
                else: deleted.discard(int(ident))
                continue
            shift_since=api_time(previous.get('deferred_since',{}).get(ident,baseline))
            if at-shift_since>timedelta(days=89): raise WatchError('history_retention_gap_needs_review')
            changes,_,_=replay(history,before,users,jason,shift_since,at)
            eligible=bool(before and before['published'] and any(
                r and qualify(r['user_id'],users,jason) for r in (before,after)))
            different=before and after and any(before.get(k)!=after.get(k) for k in FIELDS if k!='updated_at')
            is_delete=before and not after and int(ident) in deleted
            if changes or (eligible and (different or is_delete)):
                detail_before=before or getattr(source,'history_records',{}).get(ident)
                if detail_before or after:
                    body=summary(ident,detail_before,after,changes,users)+uncertainty_notice(history,users)
                else:
                    body=(f'Shift ID: {ident}\nShift details are unavailable from When I Work; review history.\n'+
                          '\n'.join(f'{e["type"]}: {e["attributes"].get("actor") or "Actor not supplied"} at {e["attributes"]["at"]}' for e in changes)+
                          uncertainty_notice(history,users))
                alerts.append((digest(['shift',ident,before,after,changes]),'WIW published supervisor shift changed',body))
        for swap in swaps.values():
            if swap['type'] not in (1,2) or not since<api_time(swap['created_at'])<=at: continue
            targets={swap['shift_id']}
            if swap['type']==1:
                statuses=swap.get('statuses') or []
                if not isinstance(statuses,list): raise WatchError('invalid_swap_targets')
                for entry in statuses:
                    if not isinstance(entry,dict): raise WatchError('invalid_swap_targets')
                    target=entry.get('shift_id')
                    if type(target) is int and target>0: targets.add(target)
                accepted=swap.get('accepted_id')
                if type(accepted) is int and accepted>0: targets.add(accepted)
            for target in sorted(targets):
                ident=str(target);before=old_shifts.get(ident)
                current=shifts.get(ident) or swap_shifts.get(ident)
                history=histories.get(ident)
                if history is None: history=source.history(target);histories[ident]=history
                _,uid,published=replay(history,before,users,jason,since,api_time(swap['created_at']))
                if not published or not qualify(uid,users,jason): continue
                current=current or getattr(source,'history_records',{}).get(ident)
                if not (current or before): raise WatchError('swap_shift_details_missing')
                kind='Swap' if swap['type']==1 else 'Drop'
                creator=users.get(str(swap.get('creator_id')),{}).get('name','Actor not supplied')
                body=f'{kind} requested for a published supervisor shift.\nRequest ID: {swap["id"]}\nRequested by: {creator}\n'+summary(ident,before,current,[],users)+uncertainty_notice(history,users)
                alerts.append((digest(['swap',swap['id'],target]),f'WIW supervisor shift {kind.lower()} requested',body))
    return {'shifts':shifts,'deleted':sorted(deleted),'checked_at':at.isoformat(),'deferred_since':deferred,
            'missing_history':getattr(source,'missing_history',[])},alerts


def check_once(factory=SessionLocal,source=None,at=None,force=False):
    cfg=settings()
    if not cfg.shift_watch_enabled: return 'disabled'
    if cfg.wiw_mode!='live' or not cfg.wiw_account_id: raise WatchError('live_read_connection_required')
    at=utc(at or now());key=cfg.wiw_account_id
    with factory() as db:
        if not db.get(ShiftWatchState,key):
            db.add(ShiftWatchState(account_id=key,snapshot={},slot='',last_error=''))
            try: db.commit()
            except IntegrityError: db.rollback()
        state=db.scalar(select(ShiftWatchState).where(ShiftWatchState.account_id==key).with_for_update(skip_locked=True))
        if not state: return 'busy'
        if not force and (state.slot==slot(at) or (state.next_attempt and utc(state.next_attempt)>at)): return 'not_due'
        try:
            snapshot,alerts=collect(source or Source(),state.snapshot,at)
        except Exception as exc:
            # Cursor and snapshots remain unchanged after any incomplete read.
            state.last_error=str(exc) if isinstance(exc,WatchError) else type(exc).__name__
            state.next_attempt=at+timedelta(minutes=15);db.commit()
            logger.warning('Shift monitor check failed: %s',state.last_error)
            return 'failed'
        for event_key,subject,body in alerts:
            for recipient in RECIPIENTS:
                exists=db.scalar(select(ShiftWatchAlert.id).where(ShiftWatchAlert.account_id==key,
                    ShiftWatchAlert.event_key==event_key,ShiftWatchAlert.recipient==recipient))
                if not exists: db.add(ShiftWatchAlert(account_id=key,event_key=event_key,recipient=recipient,
                    subject=subject,body=body,status='queued',last_error=''))
        initial=state.checked_at is None
        state.snapshot=snapshot;state.checked_at=at;state.slot=slot(at);state.last_error='';state.next_attempt=None
        db.commit()
        return 'baseline' if initial else f'checked:{len(alerts)}'


def deliver(factory=SessionLocal,sender=None):
    cfg=settings()
    if not (cfg.shift_watch_enabled and cfg.shift_watch_send_enabled and cfg.email_enabled): return 0
    if sender is None:
        from .mailer import send_email
        sender=send_email
    sent=0
    for _ in range(20):
        with factory() as db:
            row=db.scalar(select(ShiftWatchAlert).where(ShiftWatchAlert.account_id==cfg.wiw_account_id,
                ShiftWatchAlert.status=='queued').order_by(ShiftWatchAlert.id).limit(1).with_for_update(skip_locked=True))
            if not row: break
            if row.recipient not in RECIPIENTS:
                row.status='cancelled';db.commit();continue
            # Durable claim before external send. Crash/ambiguous send is reviewed, never blindly replayed.
            row.status='sending';db.commit()
            item=SimpleNamespace(id=f'shift-{row.id}',recipient=row.recipient,subject=row.subject,
                body=row.body,link='https://app.wheniwork.com/',link_label='Open When I Work')
            try: sender(item)
            except Exception as exc:
                row.status='needs_review';row.last_error=type(exc).__name__[:160]
            else: row.status='sent';row.sent_at=now();sent+=1
            db.commit()
    return sent


def run_loop():
    while True:
        try:
            check_once();deliver()
        except Exception:
            logger.exception('Shift monitor stopped this iteration; existing approval worker remains active.')
        time.sleep(30)


def start_thread():
    if settings().shift_watch_enabled:
        threading.Thread(target=run_loop,name='shift-watch',daemon=True).start()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--preview',action='store_true',help='Read WIW and show counts; no writes or emails.')
    parser.add_argument('--status',action='store_true',help='Show monitor health and delivery counts; no WIW calls.')
    parser.add_argument('--once',action='store_true',help='Run a due check; respects enable switches.')
    args=parser.parse_args()
    if args.status:
        from sqlalchemy import func
        with SessionLocal() as db:
            key=settings().wiw_account_id
            state=db.get(ShiftWatchState,key)
            counts=dict(db.execute(select(ShiftWatchAlert.status,func.count()).where(
                ShiftWatchAlert.account_id==key).group_by(ShiftWatchAlert.status)).all())
            print(json.dumps({'enabled':settings().shift_watch_enabled,
                'sending_enabled':settings().shift_watch_send_enabled,
                'last_check':str(state.checked_at) if state else None,
                'last_error':state.last_error if state else '', 'delivery_counts':counts,
                'missing_history':state.snapshot.get('missing_history',[]) if state else []}))
    elif args.preview:
        with SessionLocal() as db:
            state=db.get(ShiftWatchState,settings().wiw_account_id)
            snapshot,alerts=collect(Source(),state.snapshot if state else {},now())
        print(json.dumps({'shifts':len(snapshot['shifts']),'alerts':len(alerts),
            'recipients':RECIPIENTS,'baseline':not bool(state and state.checked_at),'writes':False,'emails_sent':0}))
    elif args.once: print(check_once())
    else: parser.error('Choose --preview, --status or --once.')


if __name__=='__main__': main()
