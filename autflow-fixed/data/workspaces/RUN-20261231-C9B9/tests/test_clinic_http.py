"""Black-box acceptance on an ephemeral HTTP port, using a clean data directory."""
import json
import urllib.request as u
import urllib.error
import http.cookiejar
import concurrent.futures
import threading
import contextlib
from src.app import create_app
from src.m1.models import DEFAULT_USERS

@contextlib.contextmanager
def running(root):
    with create_app(data_dir=str(root), port=0) as httpd:
        worker = threading.Thread(target=httpd.serve_forever,daemon=True)
        worker.start()
        try:
            yield 'http://127.0.0.1:'+str(httpd.server_port)
        finally:
            httpd.shutdown()
            worker.join(3)

def test_real_http(tmp_path,monkeypatch):
    monkeypatch.setenv('APP_NOW','2030-03-05T00:00:00Z')
    accounts = {}
    for row in DEFAULT_USERS:
        name=row['username']
        label='admin' if name=='admin1' else name.replace('patient','p').replace('doctor','d')
        accounts[label]=dict(username=name,password=row['password'])
    assert all('p'+str(i) in accounts for i in range(1,11))
    with running(tmp_path) as base:
        def session():
         return u.build_opener(u.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        def request(client,path,data=None,status=200):
         req=u.Request(base+'/api/'+path,data=None if data is None else json.dumps(data).encode(),headers={'Content-Type':'application/json'})
         try:r=client.open(req,timeout=12)
         except urllib.error.HTTPError as ex:r=ex
         with r:
          content=r.read().decode()
          if status is None:return r.status
          assert r.status==status,(path,status,r.status,content[:180])
          return json.loads(content)
        def login(user):
         c=session();request(c,'auth/login',accounts[user]);return c
        request(session(),'appointments/mine',status=401)
        ad,a,b,c,d,e=map(login,['admin','p1','p2','p3','d1','d2'])
        print('PASS 访客限制及三类会话')
        def slot(doc,start,end,client=ad,status=201,cap=1):
         return request(client,'schedules',dict(doctorId=doc,date='2030-03-05',startTime=start,endTime=end,capacity=cap),status)
        slot('d1','09:00','09:30',a,403);slot('d1','09:00','09:30',d,403)
        slot('d1','09:00','09:30',status=400,cap=51)
        s=slot('d1','09:00','09:30')['id']
        slot('d1','09:15','09:45',status=409)
        t=slot('d2','09:15','09:45')['id']
        request(a,'audit-logs',status=403);request(d,'audit-logs',status=403)
        print('PASS 角色权限、容量与同医生时间冲突')
        def book(user,sch=s,status=201):
         return request(user,'appointments',{'scheduleId':sch},status)
        def queue(user,status=201):
         return request(user,'waitlist',{'scheduleId':s},status)
        book(ad,status=403);book(d,status=403);queue(b,409)
        appt=book(a)['id'];book(a,status=409);book(a,t,409);book(b,status=409)
        assert queue(b)['position']==1
        queue(b,409);book(b,t);assert queue(c)['position']==2
        def action(user,item,name,status=200,body=None):
         return request(user,'appointments/'+item+'/'+name,body or {},status)
        action(d,appt,'cancel',403);action(a,appt,'cancel');action(a,appt,'cancel',409)
        def rows(v):
         if isinstance(v,list):return v
         return next(x for x in v.values() if isinstance(x,list))
        wait=rows(request(ad,'waitlist?scheduleId='+s))
        assert [x['status'] for x in sorted(wait,key=lambda x:x['position'])]==['waiting','promoted'],wait
        assert request(ad,'schedules/'+s)['bookedCount']==1
        promoted=next(x for x in rows(request(c,'appointments/mine')) if x['scheduleId']==s and x['status']=='booked')
        print('PASS 候补去重、取消、跳过冲突者、第二位自动转正')
        note={'note':'已就诊'};i=promoted['id']
        action(e,i,'complete',403,note);action(d,i,'complete',400)
        assert action(d,i,'complete',200,note)['status']=='completed'
        action(d,i,'complete',409,note);action(a,appt,'complete',403,note)
        print('PASS 医生归属、就诊备注与重复完成')
        q=slot('d1','14:00','14:30')['id']
        pool=[login(k) for k in accounts if k.startswith('p') and k[1:].isdigit()][:10]
        barrier=threading.Barrier(len(pool))
        def compete(user):
         barrier.wait(10);return book(user,q,None)
        with concurrent.futures.ThreadPoolExecutor(len(pool)) as executor:codes=list(executor.map(compete,pool))
        assert sorted(codes)==[201]+[409]*(len(pool)-1),codes
        assert request(ad,'schedules/'+q)['bookedCount']==1
        print('PASS 抢最后一号',codes)
        stats=request(ad,'stats')
        assert all(isinstance(stats[k],int) for k in ['bookedCount','cancelledCount','completedCount','waitingCount','scheduleCount'])
        assert len(rows(request(ad,'audit-logs')))>=5
        print('PASS 统计审计',stats)

        assert len(codes)==10
        for user,path,text in [(ad,'admin','统计审计'),(c,'patient','我的预约'),(d,'doctor','我的病人')]:
            assert text in user.open(base+'/'+path).read().decode()
        assert '登录工作台' in u.urlopen(base+'/').read().decode()
    with running(tmp_path) as base:
        assert request(login('admin'),'stats')==stats
        assert any(row['id']==i and row['status']=='completed' and row['note']=='已就诊'
                   for row in rows(request(login('p3'),'appointments/mine')))

def test_beijing_live_cutoff(tmp_path, monkeypatch):
    import src.app as clinic
    from datetime import datetime
    import pytest
    monkeypatch.delenv('APP_NOW', raising=False)
    assert clinic.business_time('2030-03-05T00:00:00Z') == '2030-03-05T08:00:00+08:00'
    class Clock(datetime):
        stamp = '2030-03-05T08:59:59+08:00'
        @classmethod
        def now(cls,tz):
            return datetime.fromisoformat(cls.stamp).astimezone(tz)
    monkeypatch.setattr(clinic,'datetime',Clock)
    with running(tmp_path) as base:
        def post(client,path,**data):
            req = u.Request(base+'/api/'+path,json.dumps(data).encode(),{'Content-Type':'application/json'})
            return json.load(client.open(req,timeout=3))
        def login(name):
            c=u.build_opener(u.HTTPCookieProcessor(http.cookiejar.CookieJar()))
            post(c,'auth/login',username=name,password=name)
            return c
        slot=post(login('admin1'),'schedules',doctorId='d1',date='2030-03-05',
                  startTime='09:00',endTime='09:30',capacity=2)
        a,b=login('patient1'),login('patient3')
        post(a,'appointments',scheduleId=slot['id'])
        Clock.stamp='2030-03-05T09:00:00+08:00'
        with pytest.raises(urllib.error.HTTPError) as err:
            post(b,'appointments',scheduleId=slot['id'])
        assert err.value.code == 409
