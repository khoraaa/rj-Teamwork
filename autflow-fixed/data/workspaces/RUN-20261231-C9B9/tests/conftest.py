"""Provide the two occupied, overlapping schedules required by M4's isolated scenario."""
import json
import pytest

@pytest.fixture(autouse=True)
def occupied_clinics(request):
    if request.module.__name__.split('.')[-1] != 'test_m4_ac1':
        return
    directory = request.getfixturevalue('tmp_path') / 'data'
    directory.mkdir(exist_ok=True)
    slots, bookings = [], []
    for index, patient, start, end in [(1,'A','09:00','09:30'), (2,'B','09:15','09:45')]:
        period = dict(doctorId=f'd{index}',departmentId=f'dept{index}',date='2030-03-05',
                      startTime=start,endTime=end)
        slots.append(dict(period,id=f'S{index}',status='open',capacity=1,bookedCount=1))
        bookings.append(dict(period,id=f'a{index}',scheduleId=f'S{index}',patientId=patient,
                             status='booked',createdAt='2030-03-05T07:30:00+08:00'))
    for name, rows in [('schedules',slots), ('appointments',bookings)]:
        (directory / f'{name}.json').write_text(json.dumps(rows),encoding='utf-8')
