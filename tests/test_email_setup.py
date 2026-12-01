import re
from datetime import timedelta
import pytest
from sqlalchemy import select
from app import email_login
from app.config import settings
from app.models import EmailLoginCode, User, now
from app.security import hasher

@pytest.fixture
def mail_setup(monkeypatch):
    cfg = settings()
    monkeypatch.setattr(cfg, 'wiw_mode', 'live')
    monkeypatch.setattr(cfg, 'wiw_account_id', 123)
    monkeypatch.setattr(cfg, 'email_enabled', True)
    rows = [dict(id=1, account_id=123, email='employee@example.com', activated=True, is_deleted=False)]
    monkeypatch.setattr(email_login.WIW, 'call', lambda *a, **kw: {'users': rows})
    sent = []
    monkeypatch.setattr('app.mailer.send_email', lambda item: sent.append(item))
    return rows, sent


def csrf(client, path='/login/email/setup'):
    return re.search(r'name="csrf" value="([^"]+)"', client.get(path).text)[1]


def issue(client, sent, email='employee@example.com'):
    token = csrf(client)
    response = client.post('/login/email', data={'csrf': token, 'email': email})
    assert response.status_code == 200
    code = re.search(r'code is: (\d{8})', sent[-1].body)[1] if sent else '00000000'
    return token, code


def redeem(client, token, code):
    return client.post('/login/email/verify', data={'csrf': token, 'code': code,
        'password': 'new-portal-password', 'confirm': 'new-portal-password'})


def test_password_setup_and_login(client, db, mail_setup):
    rows, sent = mail_setup
    token, code = issue(client, sent)
    response = redeem(client, token, code)
    assert 'Your portal password is ready' in response.text
    user = db.get(User, 1)
    assert hasher.verify(user.password_hash, 'new-portal-password')
    assert user.role == 'employee'
    assert db.scalar(select(EmailLoginCode)) is None
    token = csrf(client, '/login/email')
    response = client.post('/login', data={'csrf': token, 'email': user.email,
        'password': 'new-portal-password'}, follow_redirects=False)
    assert response.status_code == 303


@pytest.mark.parametrize('case', ['wrong_email', 'archived', 'duplicate', 'disabled'])
def test_no_setup_for_ineligible(client, db, mail_setup, case):
    rows, sent = mail_setup
    email = 'employee@example.com'
    if case == 'wrong_email': email = 'different@example.com'
    if case == 'archived': rows[0]['is_deleted'] = True
    if case == 'duplicate': rows.append(dict(rows[0], id=10))
    if case == 'disabled':
        db.get(User, 1).active = False
        db.commit()
    issue(client, sent, email)
    assert not sent
    assert db.scalar(select(EmailLoginCode)) is None


@pytest.mark.parametrize('case', ['expired', 'changed_email', 'archived', 'wrong_code', 'changed_credentials'])
def test_recheck_before_password_change(client, db, mail_setup, case):
    rows, sent = mail_setup
    token, code = issue(client, sent)
    original = db.get(User, 1).password_hash
    if case == 'expired':
        db.scalar(select(EmailLoginCode)).expires = now() - timedelta(minutes=1)
        db.commit()
    if case == 'changed_email': rows[0]['email'] = 'changed@example.com'
    if case == 'archived': rows[0]['is_deleted'] = True
    if case == 'wrong_code': code = '99999999' if code != '99999999' else '88888888'
    if case == 'changed_credentials':
        db.get(User, 1).email = 'changed@example.com'
        db.commit()
    assert 'invalid or expired' in redeem(client, token, code).text
    assert db.get(User, 1).password_hash == original


def test_resend_invalidates_old_code(client, db, mail_setup):
    rows, sent = mail_setup
    token, old = issue(client, sent)
    token, new = issue(client, sent)
    assert 'invalid or expired' in redeem(client, token, old).text
    assert 'Your portal password is ready' in redeem(client, token, new).text


def test_pages(client):
    assert 'First time signing in?' in client.get('/login/email').text
    assert 'Email me setup instructions' in client.get('/login/email/setup').text


def test_five_bad_codes_invalidate_setup(client, db, mail_setup):
    _, sent = mail_setup
    token, code = issue(client, sent)
    wrong = '99999999' if code != '99999999' else '88888888'
    for _ in range(5):
        assert 'invalid or expired' in redeem(client, token, wrong).text
    assert db.scalar(select(EmailLoginCode)) is None
    assert 'invalid or expired' in redeem(client, token, code).text


def test_no_code_or_password_in_storage_or_response(client, db, mail_setup):
    _, sent = mail_setup
    token, code = issue(client, sent)
    item = db.scalar(select(EmailLoginCode))
    assert code not in item.code_hash
    assert code not in client.get('/login/email/setup').text
    assert client.post('/login/email', data={'email': 'employee@example.com'}).status_code == 403


def test_delivery_failure_does_not_leave_usable_code(client, db, mail_setup, monkeypatch):
    def fail(item):
        raise RuntimeError('provider unavailable')
    monkeypatch.setattr('app.mailer.send_email', fail)
    issue(client, [])
    assert db.scalar(select(EmailLoginCode)) is None


def test_archived_duplicate_does_not_block_active_account(client, db, mail_setup):
    rows, sent = mail_setup
    rows.append(dict(rows[0], id=10, activated=False, is_deleted=True))
    token, code = issue(client, sent)
    assert len(sent) == 1
    assert db.scalar(select(EmailLoginCode)).user_id == 1
    assert 'Your portal password is ready' in redeem(client, token, code).text
