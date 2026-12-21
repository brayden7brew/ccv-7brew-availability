"""Brenda's availability overview uses the dashboard's existing visibility query."""
from datetime import timezone
from .models import Change, User, now


def waiting(created, at):
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    minutes = max(0, int((at-created).total_seconds() // 60))
    hours = minutes // 60
    tone = 'late' if hours >= 72 else 'due' if hours >= 48 else 'recent'
    value, unit = ((hours // 24, 'day') if hours >= 24 else
                   (hours, 'hour') if hours else (minutes, 'minute'))
    return tone, f"{value} {unit}{'' if value == 1 else 's'}" if value else 'Just now'


def review_context(db, visible):
    # Project only list fields, keeping full WIW snapshots out of the response.
    query = visible.join(User, User.id == Change.employee_id).with_only_columns(
        Change.id, User.name, Change.location, Change.created, Change.status,
        Change.proposed['effective_date'].as_string().label('effective'))
    rows = db.execute(query.order_by(Change.created, Change.id)).all()
    pending, attention, history = [], [], []
    processing = False
    for row in rows:
        if row.status == 'pending':
            pending.append(row)
        elif row.status in ('approval_failed','needs_reconciliation','queued','preparing','applying'):
            attention.append(row)
            processing |= row.status in ('queued','preparing','applying')
        else:
            history.append(row)
    history.reverse()
    at = now()
    return dict(pending=pending, attention=attention, history=history, processing=processing,
                stands=sorted({row.location for row in rows}),
                waits={row.id:waiting(row.created, at) for row in pending})
