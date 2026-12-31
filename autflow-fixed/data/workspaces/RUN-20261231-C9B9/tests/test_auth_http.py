"""Check cookie handling using local demo data only."""
from src.api.m1 import handle_request
from src.m1.models import DEFAULT_USERS

def test_session_cookie(tmp_path):
    user=next(row for row in DEFAULT_USERS if row['role']=='doctor')
    cred={k:user[k] for k in ('username','password')}
    folder=str(tmp_path)
    def call(method,path,headers=None,body=None):
        return handle_request(method,path,headers,body,folder,'2030-03-04T08:00:00+08:00')
    status,data,headers=call('POST','/api/auth/login',body=cred)
    assert status==200 and 'token' not in data and 'HttpOnly' in headers['Set-Cookie']
    cookie={'cookie':headers['Set-Cookie'].split(';')[0]}
    assert call('GET','/api/me',cookie)[1]['role']=='doctor'
    assert call('GET','/admin',cookie)[0]==403
    assert call('POST','/api/auth/logout',cookie)[0]==200
    assert call('GET','/api/me',cookie)[0]==401
