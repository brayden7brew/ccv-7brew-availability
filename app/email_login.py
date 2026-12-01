"""Mailbox proof for an exact, live WIW email; never match portal notification emails."""
import hashlib
import hmac
import secrets
from datetime import timedelta, timezone
from types import SimpleNamespace
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool
from .config import settings
from .db import get_db
from .models import EmailLoginCode, LoginSession, User, now
from .notifications import valid_email
from .security import csrf, digest, hasher
from .wiw import WIW, WIWError
from .login_history import record

router = APIRouter()
ERROR = 'That code is invalid or expired. Request a new code and use the same email shown in your When I Work profile.'


def configured():
    cfg = settings()
    if cfg.wiw_mode != 'live' or not cfg.wiw_account_id or not cfg.email_enabled:
        raise HTTPException(503, 'Email sign-in is temporarily unavailable. Please contact your stand manager.')


def normalized(value):
    return value.strip().lower() if isinstance(value, str) else ''


def matched_wiw_user(email):
    """Require one unambiguous active workplace identity from a fresh roster read."""
    cfg = settings()
    result = WIW().call('GET', '/2/users', params={'show_pending': 'true', 'show_deleted': 'true'})
    rows = result.get('users')
    if not isinstance(rows, list) or result.get('more'):
        raise WIWError('Employee list could not be verified.')
    ids = set()
    matches = []
    for row in rows:
        if (not isinstance(row, dict) or type(row.get('id')) is not int or row['id'] <= 0
                or row['id'] in ids or row.get('account_id') != cfg.wiw_account_id):
            raise WIWError('Employee list could not be verified.')
        ids.add(row['id'])
        if (normalized(row.get('email')) == email
                and row.get('activated') is True and row.get('is_deleted') is False):
            matches.append(row)
    if len(matches) != 1:
        return None
    row = matches[0]
    return row['id'] if row.get('activated') is True and row.get('is_deleted') is False else None


def code_hash(challenge, code):
    return hmac.new(settings().secret_key.encode(),
                    ('email-login:' + challenge + ':' + code).encode(), hashlib.sha256).hexdigest()


def version(user):
    return digest(user.email + '\n' + user.password_hash + '\n' + str(user.wiw_user_id))


@router.get('/login/email')
def email_login_page(request: Request):
    from .main import page
    return page(request, 'login.html', wiw_login=False, social_login=True)


@router.get('/login/email/setup')
def email_setup_page(request: Request):
    from .main import page
    return page(request, 'email_login.html', code_step=bool(request.session.get('email_login_challenge')) and request.query_params.get('new') != '1')


@router.post('/login/email')
async def request_code(request: Request, db=Depends(get_db)):
    from .main import page, limit_login
    form = await request.form(max_fields=4)
    return await run_in_threadpool(request_code_checked, request, db, form)


def request_code_checked(request, db, form):
    from .main import page, limit_login
    csrf(request, form.get('csrf'))
    configured()
    email = normalized(form.get('email'))
    if len(email) > 254 or not valid_email(email):
        raise HTTPException(422, 'Enter the email shown in your When I Work profile.')
    limit_login(request, db, 'email-code-request:' + email, method='email_code')
    # Same response and random browser challenge for matching and nonmatching addresses.
    challenge = secrets.token_urlsafe(32)
    request.session['email_login_challenge'] = challenge
    try:
        uid = matched_wiw_user(email)
    except WIWError:
        record(db, email, 'email_code', 'unavailable')
        raise HTTPException(503, 'We could not check When I Work right now. Please try again later.') from None
    user = db.scalar(select(User).where(User.wiw_user_id == uid).with_for_update()) if uid else None
    code = None
    if user and user.active and not db.scalar(select(User.id).where(User.email == email, User.id != user.id)):
        db.execute(delete(EmailLoginCode).where(EmailLoginCode.user_id == user.id))
        code = f'{secrets.randbelow(100000000):08d}'
        db.add(EmailLoginCode(digest=digest(challenge), user_id=user.id,
            account_id=settings().wiw_account_id, email=email, code_hash=code_hash(challenge, code),
            credential_version=version(user), expires=now() + timedelta(minutes=10), attempts=0))
    db.commit()
    outcome = 'code_requested'
    if code is not None:
        from .mailer import send_email
        item = SimpleNamespace(id='signin-' + secrets.token_hex(12), recipient=email,
            subject='Set up your CCV 7 Brew portal password', link=settings().public_base_url.rstrip('/') + '/login/email/setup',
            link_label='Open portal password setup',
            body=f'Your portal password setup code is: {code}\n\nReturn to the browser where you requested this code and enter it there. '
                 'The code expires in 10 minutes and works once. Do not share it with anyone. '
                 'Use it to create a separate portal password. Your When I Work password stays unchanged. '
                 'If you did not request this code, you can ignore this email.')
        try:
            send_email(item)
        except Exception:
            # Never log the code, provider response or credentials. Do not blindly resend.
            db.execute(delete(EmailLoginCode).where(EmailLoginCode.digest == digest(challenge)))
            db.commit()
            outcome = 'code_delivery_failed'
    record(db, email, 'email_code', outcome, user if user and user.active else None)
    return page(request, 'email_login.html', code_step=True)


@router.post('/login/email/verify')
async def verify_code(request: Request, db=Depends(get_db)):
    from .main import page, limit_login
    form = await request.form(max_fields=6)
    return await run_in_threadpool(verify_code_checked, request, db, form)


def verify_code_checked(request, db, form):
    from .main import page, limit_login
    csrf(request, form.get('csrf'))
    configured()
    password = str(form.get('password', ''))
    if not 8 <= len(password) <= 1024 or password != str(form.get('confirm', '')):
        return page(request, 'email_login.html', code_step=True, error='Passwords must match and contain at least 8 characters.')
    challenge = request.session.get('email_login_challenge', '')
    limit_login(request, db, 'email-code-verify:' + digest(challenge))
    key = digest(challenge)
    uid = db.scalar(select(EmailLoginCode.user_id).where(EmailLoginCode.digest == key)) if challenge else None
    # Use the same lock order as issuance. Consume the code and set the password in one transaction.
    user = db.scalar(select(User).where(User.id == uid).with_for_update()) if uid else None
    item = db.scalar(select(EmailLoginCode).where(EmailLoginCode.digest == key)
                     .with_for_update().execution_options(populate_existing=True)) if user else None
    if (not item or not user.active or item.account_id != settings().wiw_account_id
            or item.expires.replace(tzinfo=timezone.utc) <= now() or item.attempts >= 5
            or item.credential_version != version(user)):
        if item: db.delete(item)
        db.commit()
        return page(request, 'email_login.html', code_step=True, error=ERROR)
    supplied = str(form.get('code', '')).strip()
    item.attempts += 1
    if len(supplied) != 8 or not supplied.isascii() or not supplied.isdigit() or not hmac.compare_digest(item.code_hash, code_hash(challenge, supplied)):
        if item.attempts >= 5: db.delete(item)
        record(db, item.email, 'email_code', 'code_invalid', user)
        return page(request, 'email_login.html', code_step=True, error=ERROR)
    try:
        live_uid = matched_wiw_user(item.email)
    except WIWError:
        db.commit()
        raise HTTPException(503, 'We could not check When I Work right now. Please try again later.') from None
    if live_uid != user.wiw_user_id:
        email = item.email
        db.delete(item)
        record(db, email, 'email_code', 'membership', user)
        return page(request, 'email_login.html', code_step=True, error=ERROR)
    email = item.email
    db.delete(item)
    user.email = email
    user.password_hash = hasher.hash(password)
    db.execute(delete(LoginSession).where(LoginSession.user_id == user.id))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return page(request, 'email_login.html', code_step=True, error='This email cannot be used for portal access. Contact your stand manager.')
    record(db, email, 'email_code', 'password_created', user)
    request.session.clear()
    return page(request, 'login.html', wiw_login=False, social_login=True, setup_complete=True)
