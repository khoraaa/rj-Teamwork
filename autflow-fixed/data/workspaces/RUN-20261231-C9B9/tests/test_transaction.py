import concurrent.futures
import json
import threading
import pytest
from src.m3 import service as ap
from src.m4 import service as wl

NOW='2030-03-05T08:00:00+08:00'

def seed(root):
    slot=dict(id='s1',doctorId='d1',departmentId='dept1',date='2030-03-05',startTime='09:00',
              endTime='09:30',capacity=1,bookedCount=0,status='open')
    (root/'schedules.json').write_text(json.dumps([slot]))

def test_unknown_and_empty(tmp_path):
    seed(tmp_path)
    for slot, code in [('unknown',404),('s1',409)]:
        with pytest.raises(wl.ApiError) as err:
            wl.join_waitlist(slot,'p2',str(tmp_path),NOW)
        assert err.value.status==code

def test_race(tmp_path):
    seed(tmp_path)
    gate=threading.Barrier(10)
    def book(i):
        gate.wait(timeout=5)
        try:
            ap.create_appointment('p'+str(i),'s1',str(tmp_path),NOW)
            return 201
        except ap.ApiError as e:
            return e.status
    with concurrent.futures.ThreadPoolExecutor(10) as pool:
        assert sorted(pool.map(book,range(10)))==[201]+[409]*9
    assert len(json.loads((tmp_path/'appointments.json').read_text()))==1

def test_promotion_write_error_rolls_back(tmp_path,monkeypatch):
    seed(tmp_path)
    folder=str(tmp_path)
    a=ap.create_appointment('p1','s1',folder,NOW)
    wl.join_waitlist('s1','p2',folder,NOW)
    def snapshot():
        return {p.name:p.read_bytes() for p in tmp_path.glob('*.json')}
    before=snapshot()
    write=wl.write_collection
    def fail(name,*args,**kwargs):
        if name=='waitlist.json':
            raise OSError('simulated disk failure')
        return write(name,*args,**kwargs)
    with monkeypatch.context() as m:
        m.setattr(wl,'write_collection',fail)
        with pytest.raises(ap.ApiError):
            ap.cancel_appointment(a['id'],'p1','patient',folder,NOW)
    assert snapshot()==before
    ap.cancel_appointment(a['id'],'p1','patient',folder,NOW)
    assert json.loads((tmp_path/'waitlist.json').read_text())[0]['status']=='promoted'
