from datetime import timedelta
from app.models import Change, User, now
from app.time_off_policy import BRENDA_WIW_ID
from app.availability_review import waiting
from test_portal import sign_in


def test_brenda_overview(client, db):
    manager=db.get(User,2)
    manager.wiw_user_id=BRENDA_WIW_ID
    at=now()
    def add(hours,status='pending',location='North',action='weekly'):
        row=Change(employee_id=1,wiw_user_id=1,location=location,action=action,
                   status=status,before={},proposed={'effective_date':'2027-01-18'},
                   read_start='',read_end='',created=at-timedelta(hours=hours))
        db.add(row)
        return row
    newer=add(12)
    older=add(74)
    issue=add(50,'needs_reconciliation')
    hidden=[add(10,'withdrawn'),add(11,location='South'),add(15,action='time_off')]
    for i in range(55): add(i,'applied')
    db.commit()
    token=sign_in(client,'manager@test.local')
    html=client.get('/requests').text
    def link(row): return f'href="/requests/{row.id}"'
    assert html.index(link(older))<html.index(link(newer))<html.index(link(issue))<html.index('<details')
    assert all(link(row) not in html for row in hidden)
    assert html.count('data-stand="North"')==58
    assert 'Jan 18, 2027' in html and '3 days' in html and '12 hours' in html
    client.post('/employee-view',data={'csrf':token})
    assert 'review-stand' not in client.get('/requests').text


def test_other_managers_keep_cards(client,db):
    db.get(User,2).name='Brenda Creamer'
    db.commit()
    sign_in(client,'manager@test.local')
    html=client.get('/requests').text
    assert 'review-stand' not in html and 'Pending approvals and requests needing attention' in html


def test_wait_colors():
    at=now()
    assert [waiting(at-timedelta(hours=h),at)[0] for h in (47,48,71,72)]==['recent','due','due','late']
