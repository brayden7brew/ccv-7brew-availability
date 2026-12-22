"""Confirm journaled approvals by reading WIW. Never dispatch operations."""
import logging
from datetime import date, timedelta
from time import monotonic

from dateutil.parser import parse
from sqlalchemy import select

from .config import settings
from .db import SessionLocal
from .models import Audit, Change, User
from .weekly import local_today, timeline, timeline_ids
from .wiw import WIW
from .workflow import allowed, audit


def latest(db, change, *events):
    return db.scalar(select(Audit).where(Audit.change_id == change.id,
        Audit.event.in_(events)).order_by(Audit.id.desc()).limit(1))


def confirm_time_off(db, change, actor, api):
    from .time_off import can_review, enabled, interval
    from .time_off_import import imported, signature
    from .time_off_wiw import verify

    start, end = interval(change.proposed)
    if start.date() < local_today() or not enabled(db, actor) or not can_review(db, actor, change):
        return False
    op = latest(db, change, 'operation_started')
    if not op or op.actor_id != actor.id:
        return False
    if imported(change):
        ident = change.event_id
        if (change.before.get('wiw_decision', 2) != 2 or
                op.details != dict(action='update_time_off', wiw_id=ident, status=2)):
            return False
    else:
        created = latest(db, change, 'time_off_created')
        if not created or created.id <= op.id or created.actor_id != actor.id:
            return False
        ident = created.details['id']
        if change.event_id not in (None, ident):
            return False
    if type(ident) is not int or ident <= 0 or db.scalar(select(Change.id).where(
            Change.action == 'time_off', Change.event_id == ident, Change.id != change.id)):
        return False
    current = api.call('GET', f'/2/requests/{ident}')['request']
    if (current['id'] != ident or current['status'] != 2 or current['user_status'] != 2
            or current['account_id'] != settings().wiw_account_id or current['user_id'] != change.wiw_user_id
            or parse(current['start_time']) != start
            or parse(current['end_time']) != end - timedelta(seconds=int(change.proposed['full_day']))):
        return False
    if imported(change):
        original = change.before['request']
        if signature(current) != signature(original) or current.get('days_requested') != original.get('days_requested'):
            return False
    else:
        payload = op.details['payload']
        if payload['status'] != 2 or payload['user_status'] != 2 or payload['paid'] is not False:
            return False
        verify(current, payload)
    change.event_id = ident
    change.status = 'reconciled_applied'
    audit(db, change, None, change.status, {'wiw_id': ident, 'automatic': True})
    return True


def confirm_week(db, change, actor, api):
    from .weekly_workflow import reconcile_weekly
    plan = latest(db, change, 'approved', 'recovery_plan')
    failed = latest(db, change, 'write_uncertain')
    if (not plan or plan.event != 'approved' or plan.actor_id != actor.id
            or not failed or failed.id <= plan.id or not failed.details.get('final_verification')
            or plan.details.get('dry_run') is not False or not plan.details.get('operations')
            or plan.details['weekly_schedule'] != change.proposed or not allowed(db, actor, change)
            or date.fromisoformat(change.proposed['effective_date']) < local_today()
            or timeline_ids(timeline(db, change.employee_id, False)) != change.before['timeline_ids']):
        return False
    reconcile_weekly(db, None, change, 'applied', 'Automatically verified against the approved plan.', api,
                     require_journal_ids=True)
    return True


def reconcile_once(factory=SessionLocal, api_factory=WIW):
    if settings().dry_run or settings().wiw_mode != 'live':
        return 0
    eligible = (Change.status == 'needs_reconciliation', Change.dry_run.is_(False),
                Change.action.in_(['time_off', 'weekly']))
    with factory() as db:
        candidates = db.execute(select(Change.id, Change.employee_id).where(*eligible)).all()
    completed = 0
    for ident, uid in candidates:
        try:
            with factory() as db:
                person = db.scalar(select(User).where(User.id == uid).with_for_update(skip_locked=True))
                if not person or not person.active:
                    continue
                row = db.scalar(select(Change).where(*eligible, Change.id == ident,
                    Change.employee_id == uid, Change.location == person.location,
                    Change.wiw_user_id == person.wiw_user_id).with_for_update(skip_locked=True))
                if not row or not row.manager_id or row.manager_id == uid:
                    continue
                actor = db.get(User, row.manager_id)
                if not actor or not actor.active:
                    continue
                confirm = confirm_time_off if row.action == 'time_off' else confirm_week
                if confirm(db, row, actor, api_factory(deadline=monotonic() + 45)):
                    db.commit()
                    completed += 1
        except Exception as exc:
            logging.warning('Request %s remains unresolved (%s)', ident, type(exc).__name__)
    return completed
