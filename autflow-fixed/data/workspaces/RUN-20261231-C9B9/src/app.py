"""Local clinic application. Run python -m src.app."""
import json
from datetime import datetime, timedelta, timezone
import os
import sys
from html import escape
from pathlib import Path
from urllib.parse import urlsplit, parse_qsl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.api import m1 as auth
from src.m1 import service as users
from src.m2 import service as slots
from src.m2.models import ConflictError, NotFoundError
from src.m3 import service as bookings
from src.m4 import service as queue
from src.m5 import service as visits
from src.m6 import service as reports
from src.transaction import lock, atomic

ROOT = Path(__file__).resolve().parents[1]
TITLES={'patient':'病人','doctor':'医生','admin':'管理员'}

BEIJING = timezone(timedelta(hours=8))

def business_time(fixed=None):
    if not fixed:
        return datetime.now(BEIJING).isoformat(timespec="milliseconds")
    value = datetime.fromisoformat(fixed.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("APP_NOW 必须包含时区")
    return value.astimezone(BEIJING).isoformat()

CLOCK = """<script>
(() => {
  const el = document.getElementById("clinic-clock");
  const start = Date.parse(el.dateTime);
  const base = performance.now();
  function tick() {
    const now = start + performance.now() - base;
    el.textContent = new Date(now + 28800000).toISOString().slice(0,19).replace("T"," ");
  }
  tick();
  setInterval(tick,1000);
})();
</script>"""

def dashboard(role, user, now, fixed=False):
    title=TITLES[role]+'工作台'
    menu=''.join('<span>'+escape(label)+'</span>' for label in {'admin':['排班管理','预约总览','统计审计'],'doctor':['我的排班','我的病人'],'patient':['找医生','我的预约','候补']}[role])
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1"><title>{title} · 门诊服务</title>
    <link rel="stylesheet" href="/static/style.css">
    <body data-role="{role}"><header class="topbar"><div class="brand">门诊服务 · {title}
    <small>北京时间{'（固定演示）' if fixed else ''}　<time id="clinic-clock" datetime="{escape(now)}">{escape(now[:19].replace('T',' '))}</time></small>{'' if fixed else CLOCK}</div>
    <div class="topbar-right">{escape(user.name)}<button id="logout">退出登录</button></div></header>
    <div class="layout"><aside class="sidebar"><div class="nav-title">{title}</div>
    <nav id="nav">{menu}</nav></aside><main class="content" id="content"></main></div>
    <div class="toast" id="toast" aria-live="polite"></div>
    <script>document.querySelector('#logout').onclick=async()=>{{await fetch('/api/auth/logout',{{method:'POST'}});location.replace('/')}}</script>
    <script src="/static/view.js"></script></body></html>"""

def require(condition):
    if not condition:
        raise users.AppError(403,'forbidden','此账户无权操作')

@atomic
def create_slot(data_dir, actor, body, now):
    doc=body.get('doctorId')
    doctors={x.id:x for x in users.load_users(data_dir) if x.role=='doctor'}
    if not isinstance(doc,str) or not doc:
        raise ValueError('请选择医生')
    if doc not in doctors:
        raise users.AppError(404,'doctor_not_found','医生不存在')
    department=doctors[doc].departmentId
    if body.get('departmentId') and body['departmentId']!=department:
        raise ValueError('科室与医生不匹配')
    entry=slots.create_schedule(doc,body.get('date'),body.get('startTime'),body.get('endTime'),
                                body.get('capacity'),department,data_dir,now)
    reports.record_audit_log('schedule.create',actor,'schedule',entry['id'],entry,data_dir,now)
    return entry

def route(method,url,headers,body,folder,now,fixed=False):
    split=urlsplit(url)
    path=split.path
    query=dict(parse_qsl(split.query))
    get=method=='GET'
    if get and path=='/health':
        return 200,{'ok':True},{}
    if get and path in ('/','/index.html'):
        return 200,(ROOT/'static/index.html').read_text(encoding='utf-8'),{}
    if get and path in ('/static/view.js','/static/style.css'):
        f=ROOT/'src/m7'/Path(path).name
        return 200,f.read_text(encoding='utf-8'),{'Content-Type':('text/css' if f.suffix=='.css' else 'text/javascript')+'; charset=utf-8'}
    if path in ('/api/auth/login','/api/auth/logout'):
        return auth.handle_request(method,path,headers,body,folder,now)
    _, user=users._resolve_session(auth._read_token(headers),folder,now)
    role,uid=user.role,user.id
    actor={'role':role,'userId':uid}
    admin=role=='admin'
    if get and path[1:] in TITLES:
        require(path[1:]==role)
        return 200,dashboard(role,user,now,fixed),{}
    if get and path=='/api/me':
        return 200,dict(actor,defaultHome='/'+role,menu=users.role_menu(role),name=user.name),{}
    if path=='/api/schedules':
        if not get:
            require(admin)
            return 201,create_slot(folder,actor,body,now),{}
        doc=uid if role=='doctor' else query.get('doctorId')
        return 200,slots.list_schedules(doc,query.get('departmentId'),query.get('date'),folder)['items'],{}
    if get and path.startswith('/api/schedules/'):
        sid=path[len('/api/schedules/'):]
        if sid and '/' not in sid:
            data=slots.get_schedule(sid,folder)
            require(role!='doctor' or data['doctorId']==uid)
            return 200,data,{}
    if path=='/api/appointments' and not get:
        require(role=='patient')
        return 201,bookings.create_appointment(uid,body.get('scheduleId'),folder,now),{}
    if get and path in ('/api/appointments','/api/appointments/mine'):
        fn=visits.list_my_appointments if path.endswith('/mine') else visits.list_appointments
        data=fn(actor,query.get('date'),folder,now)
        return 200,data.get('items',data.get('appointments',data)) if isinstance(data,dict) else data,{}
    if not get and path.startswith('/api/appointments/'):
        parts=path[len('/api/appointments/'):].split('/')
        if len(parts)==2 and parts[0] and parts[1] in ('cancel','complete'):
            aid,action=parts
            if action=='cancel':
                require(admin or role=='patient')
                return 200,bookings.cancel_appointment(aid,uid,role,folder,now),{}
            require(role=='doctor')
            return 200,visits.complete_appointment(aid,body.get('note'),actor,folder,now),{}
    if path=='/api/waitlist':
        if get:
            require(admin or role=='patient')
            return 200,queue.list_waitlist(query.get('scheduleId'),role,uid,folder),{}
        require(role=='patient')
        return 201,queue.join_waitlist(body.get('scheduleId'),uid,folder,now),{}
    if get and path in ('/api/stats','/api/audit-logs'):
        require(admin)
        fn=reports.get_stats if path=='/api/stats' else reports.list_audit_logs
        return 200,fn(actor,folder,now),{}
    return 404,{'error':'not_found','message':'未找到资源'},{}

class Handler(BaseHTTPRequestHandler):
    def handle_clinic(self):
        try:
            n=int(self.headers.get('Content-Length','0'))
            if not 0<=n<=1048576:
                raise ValueError('请求大小超出限制')
            data=json.loads(self.rfile.read(n)) if n else {}
            if not isinstance(data,dict):
                raise ValueError('请提交 JSON 对象')
            with lock:
                status,payload,extra=route(self.command,self.path,dict(self.headers),data,
                                           self.server.folder,business_time(self.server.fixed_time),bool(self.server.fixed_time))
        except Exception as exc:
            code=getattr(exc,'status',None)
            if not code:
                code=409 if isinstance(exc,ConflictError) else 404 if isinstance(exc,NotFoundError) else 400 if isinstance(exc,(TypeError,ValueError)) else 500
            if code==500:
                self.log_error('%r',exc)
            status,payload,extra=code,{'error':getattr(exc,'code',f'http_{code}'),'message':str(exc) if code!=500 else '操作未完成'},{}
        is_text=isinstance(payload,str)
        content=(payload if is_text else json.dumps(payload,ensure_ascii=False)).encode()
        self.send_response(status)
        self.send_header('Content-Type',extra.pop('Content-Type',('text/html' if is_text else 'application/json')+'; charset=utf-8'))
        self.send_header('Content-Length',str(len(content)))
        self.send_header('Cache-Control','no-store')
        for key,value in extra.items():
            self.send_header(key,value)
        self.end_headers()
        self.wfile.write(content)
    do_GET=do_POST=handle_clinic

def create_app(data_dir=None,port=None):
    httpd=ThreadingHTTPServer(('127.0.0.1',int(port if port is not None else os.getenv('PORT','3000'))),Handler)
    httpd.folder=str(data_dir or os.getenv('APP_DATA_DIR') or os.getenv('DATA_DIR') or ROOT/'data')
    httpd.fixed_time=os.getenv('APP_NOW') or None
    return httpd

def main():
    with create_app() as app:
        print(f'http://127.0.0.1:{app.server_port}',flush=True)
        app.serve_forever()

if __name__=='__main__':
    main()
