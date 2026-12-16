"""Conservative eight-hour checks inside the existing Render worker.

Never writes to WIW, approves requests, or retries ambiguous operations.
"""
import logging
import threading
import time
from datetime import timedelta, timezone
from types import SimpleNamespace
import httpx
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from .config import settings
from .db import SessionLocal
from .models import (PortalHealthState, PortalHealthRun, Change, Audit, User,
                     EmailOutbox, WebhookBatch, ShiftWatchState, ShiftWatchAlert, now)
from .notifications import valid_email, wants_notifications

logger = logging.getLogger(__name__)
RECIPIENT = 'brayden@rva7brew.com'
INTERVAL = timedelta(hours=8)


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def probe():
    try:
        with httpx.Client(timeout=10, follow_redirects=False) as client:
            response = client.get(settings().public_base_url.rstrip('/') + '/healthz')
        return '' if response.status_code == 200 else f'Portal health check returned HTTP {response.status_code}.'
    except httpx.HTTPError:
        return 'The portal health check could not be reached.'


def collect(db, at, health_probe=probe):
    issues, repairs = [], []
    def issue(key, text):
        issues.append({'key': key, 'text': text})
    error = health_probe()
    if error: issue('portal-unreachable', error)
    for c, person in db.execute(select(Change, User).join(User, User.id == Change.employee_id).where(
            User.active.is_(True), Change.status.in_(['submission_check', 'submission_failed', 'conflict', 'approval_failed', 'needs_reconciliation',
                'queued', 'withdrawal_queued', 'preparing', 'applying']))):
        latest = db.scalar(select(func.max(Audit.created)).where(Audit.change_id == c.id)) or c.created
        if c.status=='submission_check' and utc(at)-utc(c.created)<timedelta(hours=1): continue
        if c.status in ('queued', 'withdrawal_queued', 'preparing', 'applying') and utc(at)-utc(latest) < timedelta(hours=1):
            continue
        path = 'time-off' if c.action == 'time_off' else 'requests'
        label = {'submission_check': 'Blackout checks have not finished; the request is saved and will retry.',
                 'submission_failed': 'Submission needs review because employee access, mapping, or dates changed.',
                 'conflict': 'The schedule changed after this request was submitted.',
                 'approval_failed': 'Approval could not finish.',
                 'needs_reconciliation': 'A change may have reached When I Work; review before retrying.'}.get(
                     c.status, 'Processing has not progressed for at least one hour.')
        issue(f'request:{c.id}:{c.status}', f'{person.name} ({c.location}), request #{c.id}: {label}\n'
              + settings().public_base_url.rstrip('/') + f'/{path}/{c.id}')
    # missing_address is assigned before sender invocation. Requeue only zero-attempt
    # messages; normal mail processing rechecks all recipient permissions before send.
    for item in db.scalars(select(EmailOutbox).where(EmailOutbox.status == 'missing_address').with_for_update(skip_locked=True)):
        user = db.get(User, item.recipient_id)
        change = db.get(Change, item.change_id)
        employee = db.get(User, change.employee_id) if change else None
        if (item.attempts == 0 and user and user.active and employee and employee.active
                and wants_notifications(user, change) and valid_email(user.notification_email or user.email)):
            item.status = 'queued'; item.next_attempt = at
            repairs.append(f'Requeued never-sent email #{item.id} because the recipient now has a valid address.')
    db.flush()
    for item in db.scalars(select(EmailOutbox).where(EmailOutbox.status.in_(['failed', 'missing_address', 'queued', 'retry']))):
        if item.status in ('queued', 'retry') and utc(at)-utc(item.next_attempt) < timedelta(hours=1): continue
        issue(f'email:{item.id}:{item.status}', f'Notification #{item.id} for request #{item.change_id} needs delivery review ({item.status}).')
    for batch in db.scalars(select(WebhookBatch).where(WebhookBatch.status.in_(['failed', 'queued', 'retry']))):
        if batch.status != 'failed' and utc(at)-utc(batch.next_attempt) < timedelta(hours=1): continue
        issue(f'employee-sync:{batch.digest}', 'An employee update from When I Work has failed or is overdue. Review employee sync logs.')
    if settings().shift_watch_enabled:
        state = db.get(ShiftWatchState, settings().wiw_account_id)
        if not state or state.last_error or not state.checked_at or utc(at)-utc(state.checked_at) > timedelta(hours=8):
            issue('shift-monitor', 'Supervisor shift monitoring needs attention; its last check failed or is overdue.')
        for alert in db.scalars(select(ShiftWatchAlert).where(
                ShiftWatchAlert.account_id == settings().wiw_account_id,
                ShiftWatchAlert.status.in_(['needs_review', 'sending', 'queued']))):
            if alert.status != 'needs_review' and utc(at)-utc(alert.created) < timedelta(hours=1): continue
            issue(f'shift-email:{alert.id}', f'Supervisor shift alert #{alert.id} needs delivery review. Do not blindly resend.')
    previous = db.scalar(select(PortalHealthRun).where(PortalHealthRun.delivery.in_(['sending','needs_review'])).order_by(PortalHealthRun.id.desc()))
    if previous:
        issue('health-email-delivery', 'A previous health-check email has unconfirmed delivery. Review its sending history before resending.')
    return sorted(issues, key=lambda x: x['key']), repairs


def check_once(factory=SessionLocal, sender=None, at=None, health_probe=probe):
    cfg = settings()
    if not cfg.portal_health_enabled: return 'disabled'
    at = utc(at or now())
    if sender is None:
        from .mailer import send_email
        sender = send_email
    with factory() as db:
        if not db.get(PortalHealthState, 1):
            db.add(PortalHealthState(id=1, next_check=at, notified=[]))
            try: db.commit()
            except IntegrityError: db.rollback()
        state = db.scalar(select(PortalHealthState).where(PortalHealthState.id == 1).with_for_update(skip_locked=True))
        if state is None: return 'busy'
        if utc(state.next_check) > at: return 'not_due'
        # Any failed scan rolls back safe repairs, but is recorded and escalated.
        try:
            with db.begin_nested():
                issues, repairs = collect(db, at, health_probe)
        except Exception as exc:
            logger.warning('Portal health scan failed: %s', type(exc).__name__)
            issues, repairs = [{'key': 'scan-failed', 'text': 'The portal check could not complete. Review worker/database logs.'}], []
        keys = [i['key'] for i in issues]
        new_issues = [i for i in issues if i['key'] not in state.notified]
        state.next_check = at + INTERVAL
        # Clear resolved signatures; repeat failures are suppressed only after send success.
        state.notified = [key for key in state.notified if key in keys]
        run = PortalHealthRun(created=at, issues=issues, repairs=repairs,
                              delivery='sending' if new_issues or repairs else 'not_needed', last_error='')
        db.add(run); db.flush()
        item = SimpleNamespace(id=f'health-{run.id}', recipient=RECIPIENT,
            subject='CCV portal check: review needed' if new_issues else 'CCV portal check: safe repair completed',
            body='Hi Brayden,\n\n' + '\n\n'.join(i['text'] for i in new_issues)
                 + ('\n\nSafe repairs completed:\n'+'\n'.join(repairs) if repairs else '')
                 + '\n\nNo approved schedules, request decisions, permissions, or submission limits were changed. '
                   'Anything requiring a decision has been left for review.',
            link=cfg.public_base_url.rstrip('/')+'/requests', link_label='Open the portal')
        # Commit the send claim first; a crash/timeout is not safe to replay.
        db.commit()
        if run.delivery != 'sending': return 'checked'
        try:
            if not cfg.email_enabled: raise RuntimeError('EmailDisabled')
            sender(item)
        except Exception as exc:
            run.delivery='needs_review'; run.last_error=type(exc).__name__[:120]
            logger.error('Portal health alert delivery needs review: run=%s error=%s', run.id, run.last_error)
        else:
            run.delivery='sent'
            state.notified=keys
        db.commit()
        return run.delivery


def run_loop():
    while True:
        try: check_once()
        except Exception:
            logger.exception('Portal health check unavailable; other worker tasks continue.')
        time.sleep(60)


def start_thread():
    if settings().portal_health_enabled:
        threading.Thread(target=run_loop, name='portal-health', daemon=True).start()


if __name__ == '__main__':
    print(check_once())
