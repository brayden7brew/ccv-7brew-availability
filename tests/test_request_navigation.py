import pytest
from app.models import User,TimeOffSettings
from test_portal import sign_in


@pytest.mark.parametrize('role,wid,separate',[
    ('employee',1,False),('manager',1,True),('admin',1,True),
    ('employee',53152214,True),('employee',53152298,True),('employee',53200018,True)])
def test_request_navigation_by_role_and_exceptions(client,db,monkeypatch,role,wid,separate):
    user=db.get(User,1);user.role=role;user.wiw_user_id=wid
    db.add(TimeOffSettings(id=1,enabled=True,everyone=True));db.commit()
    calls=[]
    class API:
        def read(self,*args): calls.append(args);return {'availabilityevents':[]}
    monkeypatch.setattr('app.main.WIW',API)
    sign_in(client)
    html=client.get('/requests').text
    header=html.split('</header>')[0]
    assert ('href="/availability" class="nav-link">My availability' in header)==separate
    assert ('My availability &amp; requests' in header)==(not separate)
    assert 'class="nav-link" href="/time-off">Time off' not in header
    assert 'aria-label="Request type"' in html
    assert 'href="/requests" aria-current="page">Availability' in html
    assert 'href="/time-off">Time off' in html
    assert ('id="calendar-heading"' in html)==(not separate)
    assert 'My requests' in html or 'All requests' in html
    if not separate:
        assert 'href="/requests?week=' in html
        assert client.get('/requests?page_number=2').status_code==200
    html=client.get('/time-off').text
    assert 'href="/time-off" aria-current="page">Time off' in html


def test_disabled_time_off_has_no_request_tab(client,db):
    sign_in(client)
    html=client.get('/requests').text
    assert 'href="/time-off"' not in html


def test_named_admin_employee_preview_uses_combined_view(client,db):
    user=db.get(User,1);user.role='admin';user.wiw_user_id=53073997;db.commit()
    csrf=sign_in(client)
    client.post('/employee-view',data={'csrf':csrf})
    html=client.get('/requests').text
    assert 'My availability &amp; requests' in html
    assert 'id="calendar-heading"' in html
    assert 'href="/availability" class="nav-link">My availability' not in html.split('</header>')[0]
