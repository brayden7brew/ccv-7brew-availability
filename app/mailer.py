"""Run `python -m app.mailer` in a worker; --once sends one batch."""
import argparse
import html
import smtplib
import ssl
import time
from datetime import timedelta
from email.message import EmailMessage
from sqlalchemy import select
from .config import settings
from .db import SessionLocal
from .models import EmailOutbox, User, Scope, Change, now
from .locations import assigned_locations
from .notifications import valid_email, wants_notifications


def send_email(item):
    cfg=settings()
    if cfg.email_provider=='microsoft_graph':
        from .microsoft_mail import send_graph
        return send_graph(item)
    message=EmailMessage()
    message['From']=cfg.email_from
    message['To']=item.recipient
    message['Subject']=item.subject
    message['Message-ID']=f'<ccv-{item.id}@{cfg.email_from.split("@")[-1]}>'
    message.set_content(item.body)
    link=getattr(item, 'link', '') or cfg.public_base_url.rstrip('/')+f'/requests/{item.change_id}'
    label=getattr(item, 'link_label', 'View request')
    message.add_alternative('<html><body><p>'+html.escape(item.body).replace('\n','<br>')+
        '</p><p><a href="'+html.escape(link,quote=True)+'">'+html.escape(label)+'</a></p></body></html>',subtype='html')
    connection=smtplib.SMTP_SSL(cfg.smtp_host,cfg.smtp_port,timeout=20,context=ssl.create_default_context()) if cfg.smtp_ssl else smtplib.SMTP(cfg.smtp_host,cfg.smtp_port,timeout=20)
    with connection as server:
        if not cfg.smtp_ssl: server.starttls(context=ssl.create_default_context())
        if cfg.smtp_username: server.login(cfg.smtp_username,cfg.smtp_password)
        if server.send_message(message): raise RuntimeError('Recipient refused')


def process_batch(factory=SessionLocal,sender=send_email):
    if not settings().email_enabled: return 0
    sent=0
    for _ in range(20):
        with factory() as db:
            item=db.scalar(select(EmailOutbox).where(EmailOutbox.status.in_(['queued','retry']),
                EmailOutbox.next_attempt<=now()).order_by(EmailOutbox.id).limit(1).with_for_update(skip_locked=True))
            if not item: break
            user=db.get(User,item.recipient_id)
            change=db.get(Change,item.change_id)
            employee=db.get(User,change.employee_id) if change else None
            # Recheck current permission so revoked managers never get queued notifications.
            permitted=bool(user and user.active and employee and employee.active and change and wants_notifications(user, change))
            if permitted and change.action=='time_off':
                from .time_off import enabled
                permitted=enabled(db,user)
            if permitted and item.event=='submitted':
                permitted=user.role in ('manager','admin') and user.id!=change.employee_id and bool(db.scalar(select(Scope.id).where(
                    Scope.manager_id==user.id,Scope.location == change.location))) and change.status=='pending'
            if not permitted:
                item.status='cancelled'; db.commit(); continue
            address=user.notification_email or user.email
            if not valid_email(address):
                item.status='missing_address'; db.commit(); continue
            path='time-off' if change.action=='time_off' else 'requests'
            item.link=settings().public_base_url.rstrip('/')+f'/{path}/{change.id}'
            item.recipient=address
            item.attempts+=1
            try:
                sender(item)
            except Exception as exc:
                # Never persist provider bodies, credentials, or connection objects.
                item.last_error=type(exc).__name__[:120]
                item.status='failed' if item.attempts>=5 else 'retry'
                item.next_attempt=now()+timedelta(minutes=min(60,2**item.attempts))
            else:
                item.status='sent'; item.last_error=''; sent+=1
            db.commit()
    return sent


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--once',action='store_true')
    args=parser.parse_args()
    if not settings().email_enabled:
        print('Email sending is disabled; approvals and employee updates remain active.', flush=True)
    from .shift_watch import start_thread
    if not args.once:
        start_thread()
        from .portal_health import start_thread as start_health_thread
        start_health_thread()
        from .blackout_snapshot import start_thread as start_blackout_thread
        start_blackout_thread()
    from .approval_worker import process_approval, expire_pending_availability
    from .weekly import local_today
    from .webhooks import process_webhooks
    from .time_off_submission import process_submission
    from .time_off import process_time_off
    from .auto_reconcile import reconcile_once
    from .portal_health import heartbeat
    from threading import Thread, Event
    last_cleanup = None

    def cleanup():
        nonlocal last_cleanup
        today = local_today()
        if today != last_cleanup:
            expire_pending_availability(today)
            last_cleanup = today

    jobs = [
        ('expiration', cleanup, 60), ('employees', process_webhooks, 5),
        ('availability', process_approval, 5), ('submission', process_submission, 5),
        ('time-off', process_time_off, 5), ('email', process_batch, 5),
        ('reconciliation', reconcile_once, 300),
    ]
    if args.once:
        for _, job, _ in jobs:
            job()
        return

    stop = Event()

    def run(name, job, delay):
        heartbeat(name)
        while not stop.is_set():
            try:
                job()
                heartbeat(name)
            except Exception as exc:
                print(f'{name} failed: {type(exc).__name__}', flush=True)
            stop.wait(delay)

    jobs.append(('time-off-2', process_time_off, 5))
    for job in jobs:
        Thread(target=run, args=job, daemon=True, name=job[0]).start()
    stop.wait()


if __name__=='__main__': main()
