"""Exercise real shared data, actor boundaries and the next eligible patient."""
from src.m2 import service as schedules
from src.m3 import service as appointments
from src.m4 import service as waitlist
from src.m5 import service as visits
from src.m6 import service as reports
import pytest

def test_conflict_then_complete(tmp_path):
    root=str(tmp_path)
    now='2030-03-05T00:00:00Z'
    def create(doc,start,end):
        return schedules.create_schedule(doc,'2030-03-05',start,end,1,'dept1',root,now)['id']
    s=create('d1','09:00','09:30')
    t=create('d2','09:15','09:45')
    a=appointments.create_appointment('p1',s,root,now)
    waitlist.join_waitlist(s,'p2',root,now)
    appointments.create_appointment('p2',t,root,now)
    waitlist.join_waitlist(s,'p3',root,now)
    appointments.cancel_appointment(a['id'],'p1','patient',root,now)
    admin={'userId':'admin1','role':'admin'}
    q=waitlist.list_waitlist(s,'admin','admin1',root)
    assert [(w['patientId'],w['status']) for w in q]==[('p2','waiting'),('p3','promoted')]
    i=q[1]['appointmentId']
    with pytest.raises(Exception) as ex:
        visits.complete_appointment(i,'跨医生',{'role':'doctor','userId':'d2'},root,now)
    assert ex.value.status==403
    assert visits.complete_appointment(i,'已就诊',{'role':'doctor','userId':'d1'},root,now)['status']=='completed'
    counts=reports.get_stats(admin,root,now)
    assert counts['waitingCount']==1 and counts['completedCount']==1
    assert len(reports.list_audit_logs(admin,root,now))>=6
