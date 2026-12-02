"""Transactional notification outbox. No network calls in approval transactions."""
import re
from sqlalchemy import select
from .config import settings
from .models import User, Scope, EmailOutbox
from .locations import assigned_locations


def valid_email(value):
    return bool(value and len(value)<=254 and re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,}",value)
        and not value.lower().endswith(('.invalid','.test','.local')))


def wants_notifications(user, change):
    if not user.notifications_enabled:
        return False
    if user.role != 'admin':
        return True
    return user.notifications_enabled and (user.notification_locations is None or
        change.location in user.notification_locations)


def enqueue_notifications(db, change, event):
    cfg=settings()
    if not cfg.email_enabled:
        return
    employee=db.get(User,change.employee_id)
    if event=='submitted':
        recipients=list(db.scalars(select(User).where(
            User.active.is_(True), User.role.in_(['manager','admin']), User.id!=employee.id,
            select(Scope.id).where(Scope.manager_id==User.id,
                Scope.location == change.location).exists())))
        if change.action=='time_off':
            from .time_off import can_review
            recipients=[u for u in db.scalars(select(User).where(User.active.is_(True),
                User.role.in_(['manager','admin']))) if can_review(db,u,change)]
        subject=f'{employee.name} requested an availability change'
        text=f'{employee.name} submitted new weekly availability starting {change.proposed.get("effective_date", "the requested date")}.\nLocations: {", ".join(assigned_locations(change))}.\nPlease sign in to review and approve or decline.'
    else:
        recipients=[employee]
        approved=event=='approved'
        subject='Your availability request was approved' if approved else 'Your availability request was declined'
        text=f'Hi {employee.name},\n\nYour weekly availability request has been {"approved" if approved else "declined"}.'
        if approved:
            if change.manager_id == change.employee_id:
                subject='Your availability update was accepted'
                text=f'Hi {employee.name},\n\nYour availability update was accepted without additional approval. Open the request to check the When I Work sync status.'
            else:
                text+='\nThis confirms the manager decision. Open the request to check the When I Work sync status.'
            if change.dry_run: text+='\nThis was a test approval; When I Work was not changed.'
        if change.manager_note: text+=f'\n\nManager note: {change.manager_note}'
    if change.action == 'time_off':
        subject = f'{employee.name} requested time off' if event=='submitted' else f'Your time-off request was {"approved" if event=="approved" else "declined"}'
        text = (f'{employee.name} submitted a time-off request. Sign in to review the dates and reason.' if event=='submitted'
                else f'Hi {employee.name},\n\nYour time-off request was {"approved" if event=="approved" else "declined"}.' + (f'\n\nManager note: {change.manager_note}' if change.manager_note else ''))
        if event=='approved' and change.dry_run:
            text+='\nThis was a test approval; When I Work was not changed.'
    path='time-off' if change.action=='time_off' else 'requests'
    link=cfg.public_base_url.rstrip('/')+f'/{path}/{change.id}'
    for user in recipients:
        if not user.active or not wants_notifications(user, change): continue
        if change.action=='time_off':
            from .time_off import enabled
            if not enabled(db,user): continue
        if db.scalar(select(EmailOutbox.id).where(EmailOutbox.change_id==change.id,
                EmailOutbox.recipient_id==user.id,EmailOutbox.event==event)):
            continue
        address=user.notification_email or user.email
        valid=valid_email(address)
        db.add(EmailOutbox(change_id=change.id,recipient_id=user.id,event=event,
            recipient=address if valid else '',subject=' '.join(subject.split())[:254],
            body=text+f'\n\nView request: {link}\n\nCCV 7 Brew Availability',
            status='queued' if valid else 'missing_address'))
