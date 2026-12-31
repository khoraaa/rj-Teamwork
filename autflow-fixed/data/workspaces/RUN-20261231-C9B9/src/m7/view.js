/* 角色工作台前端脚本：原生 JS + SVG，直接操作 DOM，调用真实接口。 */
(function () {
  'use strict';

  var ROLE = (document.body && document.body.dataset.role) || 'guest';
  var state = {
    view: null,
    me: null,
    schedules: [],
    myAppointments: [],
    doctorAppointments: [],
    allAppointments: [],
    waitlist: [],
    stats: null,
    auditLogs: [],
    filters: { doctorId: '', departmentId: '', date: '' },
    doctorFilterDate: '',
    pending: {}
  };

  /* 防重复提交：同一 key 的请求在途时直接忽略后续点击。 */
  function runOnce(key, task) {
    if (state.pending[key]) return Promise.resolve(null);
    state.pending[key] = true;
    return Promise.resolve()
      .then(task)
      .then(function (r) { delete state.pending[key]; render(); return r; },
        function (e) { delete state.pending[key]; throw e; });
  }

  function isPending(key) { return !!state.pending[key]; }

  function $(sel, root) { return (root || document).querySelector(sel); }

  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        var v = attrs[k];
        if (v === null || v === undefined || v === false) return;
        if (k === 'class') node.className = v;
        else if (k === 'text') node.textContent = v;
        else if (k.indexOf('on') === 0 && typeof v === 'function') {
          node.addEventListener(k.slice(2).toLowerCase(), v);
        } else node.setAttribute(k, v);
      });
    }
    (children || []).forEach(function (c) {
      if (c === null || c === undefined) return;
      node.appendChild(typeof c === 'string' ? document.createTextNode(c) : c);
    });
    return node;
  }

  function clear(node) {
    while (node && node.firstChild) node.removeChild(node.firstChild);
    return node;
  }

  function toast(message, kind) {
    var box = $('#toast');
    if (!box) return;
    var item = el('div', { class: 'toast-item' + (kind ? ' ' + kind : ''), text: message });
    box.appendChild(item);
    setTimeout(function () {
      if (item.parentNode) item.parentNode.removeChild(item);
    }, 3600);
  }

  function api(method, path, body) {
    var opts = {
      method: method,
      credentials: 'same-origin',
      headers: { Accept: 'application/json' }
    };
    if (body !== undefined && body !== null) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(body);
    }
    return fetch(path, opts).then(function (res) {
      return res.text().then(function (text) {
        var data = null;
        if (text) {
          try { data = JSON.parse(text); } catch (e) { data = null; }
        }
        if (!res.ok) {
          var msg = (data && (data.message || data.error)) || ('请求失败（HTTP ' + res.status + '）');
          var err = new Error(msg);
          err.status = res.status;
          err.data = data;
          throw err;
        }
        return data;
      });
    });
  }

  function asList(payload, key) {
    if (!payload) return [];
    if (Array.isArray(payload)) return payload;
    if (key && Array.isArray(payload[key])) return payload[key];
    if (Array.isArray(payload.items)) return payload.items;
    if (Array.isArray(payload.data)) return payload.data;
    return [];
  }

  function fmt(v) { return (v === null || v === undefined || v === '') ? '-' : String(v); }

  function statusTag(status) {
    var map = {
      booked: '已预约', completed: '已完成', cancelled: '已取消',
      waiting: '候补中', promoted: '已补位'
    };
    return el('span', { class: 'tag ' + (status || ''), text: map[status] || status || '-' });
  }

  function table(headers, rows, emptyText) {
    var thead = el('thead', null, [
      el('tr', null, headers.map(function (h) { return el('th', { text: h }); }))
    ]);
    var body = rows.length ? rows : [
      el('tr', null, [el('td', { class: 'empty', colspan: String(headers.length), text: emptyText || '暂无数据' })])
    ];
    return el('div', { class: 'table-wrap' }, [el('table', null, [thead, el('tbody', null, body)])]);
  }

  var NAV = {
    patient: [
      { id: 'find', label: '找医生 / 看排班' },
      { id: 'mine', label: '我的预约' },
      { id: 'waitlist', label: '候补' }
    ],
    doctor: [
      { id: 'schedules', label: '我的排班' },
      { id: 'patients', label: '我的病人' }
    ],
    admin: [
      { id: 'schedules', label: '排班管理' },
      { id: 'appointments', label: '预约总览' },
      { id: 'stats', label: '统计审计' }
    ]
  };

  function renderNav() {
    var nav = $('#nav');
    if (!nav) return;
    clear(nav);
    (NAV[ROLE] || []).forEach(function (item) {
      nav.appendChild(el('button', {
        class: 'nav-item' + (state.view === item.id ? ' active' : ''),
        type: 'button',
        text: item.label,
        onclick: function () { switchView(item.id); }
      }));
    });
  }

  function switchView(view) {
    state.view = view;
    history.replaceState(null, '', '#'+view);
    renderNav();
    refresh();
  }

  function loadSchedules() {
    var q = [];
    if (state.filters.doctorId) q.push('doctorId=' + encodeURIComponent(state.filters.doctorId));
    if (state.filters.departmentId) q.push('departmentId=' + encodeURIComponent(state.filters.departmentId));
    if (state.filters.date) q.push('date=' + encodeURIComponent(state.filters.date));
    return api('GET', '/api/schedules' + (q.length ? '?' + q.join('&') : '')).then(function (d) {
      state.schedules = asList(d, 'schedules');
    });
  }

  function loadMyAppointments() {
    return api('GET', '/api/appointments/mine').then(function (d) {
      state.myAppointments = asList(d, 'appointments');
    });
  }

  function loadMe() {
    return api('GET', '/api/me').then(function (d) { state.me = d || null; })
      .catch(function () { state.me = null; });
  }

  function currentDoctorId() {
    var me = state.me || {};
    return me.userId || me.id || me.username || me.doctorId || '';
  }

  function loadDoctorAppointments() {
    var url = '/api/appointments';
    if (state.doctorFilterDate) url += '?date=' + encodeURIComponent(state.doctorFilterDate);
    return api('GET', url).then(function (d) {
      var list = asList(d, 'appointments');
      /* 服务端已按会话过滤；前端再兜底只保留本人排班的预约，避免越权展示。 */
      var meId = currentDoctorId();
      if (meId) {
        list = list.filter(function (a) {
          return !a.doctorId || String(a.doctorId) === String(meId);
        });
      }
      state.doctorAppointments = list;
    });
  }

  function loadAllAppointments() {
    return api('GET', '/api/appointments').then(function (d) {
      state.allAppointments = asList(d, 'appointments');
    });
  }

  function loadWaitlist() {
    return api('GET', '/api/waitlist').then(function (d) {
      state.waitlist = asList(d, 'waitlist');
    });
  }

  function loadStats() {
    return api('GET', '/api/stats').then(function (d) { state.stats = d || null; });
  }

  function loadAuditLogs() {
    return api('GET', '/api/audit-logs').then(function (d) {
      state.auditLogs = asList(d, 'logs');
    });
  }

  function refresh() {
    var tasks = [];
    if (ROLE === 'patient') {
      if (state.view === 'find') tasks.push(loadSchedules());
      if (state.view === 'mine') tasks.push(loadMyAppointments());
      if (state.view === 'waitlist') tasks.push(loadWaitlist());
    } else if (ROLE === 'doctor') {
      if (!state.me) tasks.push(loadMe());
      tasks.push(loadSchedules());
      tasks.push(loadDoctorAppointments());
    } else if (ROLE === 'admin') {
      if (state.view === 'schedules') tasks.push(loadSchedules());
      if (state.view === 'appointments') tasks.push(loadAllAppointments());
      if (state.view === 'stats') tasks.push(loadStats(), loadAuditLogs());
    }
    return Promise.all(tasks).then(render).catch(function (err) {
      toast(err.message || '加载失败', 'error');
      render();
    });
  }

  /* ---------------- 病人视图 ---------------- */

  function bookSchedule(scheduleId) {
    return runOnce('book:' + scheduleId, function () {
      return api('POST', '/api/appointments', { scheduleId: scheduleId }).then(function () {
        toast('预约成功', 'ok');
        return refresh();
      }).catch(function (err) { toast(err.message || '预约失败', 'error'); });
    });
  }

  function joinWaitlist(scheduleId) {
    return runOnce('wait:' + scheduleId, function () {
      return api('POST', '/api/waitlist', { scheduleId: scheduleId }).then(function () {
        toast('已加入候补队列', 'ok');
        return refresh();
      }).catch(function (err) { toast(err.message || '加入候补失败', 'error'); });
    });
  }

  function cancelAppointment(id) {
    return runOnce('cancel:' + id, function () {
      return api('POST', '/api/appointments/' + encodeURIComponent(id) + '/cancel', {}).then(function () {
        toast('预约已取消', 'ok');
        return refresh();
      }).catch(function (err) { toast(err.message || '取消失败', 'error'); });
    });
  }

  function choices(labels, value) {
    var select = el('select', {}, Object.keys(labels).map(function(key){
      return el('option', {value:key, text:labels[key]});
    }));
    select.value = value || '';
    return select;
  }
  var doctors = {'':'全部医生',d1:'医生一 · 内科',d2:'医生二 · 外科'};
  var departments = {'':'全部科室',dept1:'内科',dept2:'外科'};

  function viewPatientFind() {
    var panel = el('section', { class: 'panel' });
    panel.appendChild(el('h2', { text: '找医生 / 看排班' }));
    panel.appendChild(el('p', { class: 'hint', text: '按医生、科室、日期筛选可预约的排班。' }));

    var doctorInput = choices(doctors,state.filters.doctorId);
    var deptInput = choices(departments,state.filters.departmentId);
    var dateInput = el('input', { type: 'date', value: state.filters.date });

    panel.appendChild(el('div', { class: 'filters' }, [
      el('label', { class: 'field' }, ['医生', doctorInput]),
      el('label', { class: 'field' }, ['科室', deptInput]),
      el('label', { class: 'field' }, ['日期', dateInput]),
      el('button', {
        class: 'primary', type: 'button', text: '查询',
        onclick: function () {
          state.filters.doctorId = doctorInput.value.trim();
          state.filters.departmentId = deptInput.value.trim();
          state.filters.date = dateInput.value.trim();
          refresh();
        }
      }),
      el('button', {
        type: 'button', text: '重置',
        onclick: function () {
          state.filters = { doctorId: '', departmentId: '', date: '' };
          refresh();
        }
      })
    ]));

    var rows = state.schedules.map(function (s) {
      var booked = Number(s.bookedCount || 0);
      var capacity = Number(s.capacity || 0);
      var full = booked >= capacity;
      return el('tr', null, [
        el('td', { text: fmt(s.id) }),
        el('td', { text: ({d1:'医生一 · d1',d2:'医生二 · d2'})[s.doctorId]||fmt(s.doctorId) }),
        el('td', { text: ({dept1:'内科 · dept1',dept2:'外科 · dept2'})[s.departmentId]||fmt(s.departmentId) }),
        el('td', { text: fmt(s.date) }),
        el('td', { text: fmt(s.startTime) + ' - ' + fmt(s.endTime) }),
        el('td', { text: booked + ' / ' + capacity }),
        el('td', null, [el('div', { class: 'row-actions' }, [
          el('button', {
            class: 'primary small', type: 'button', text: '立即预约',
            disabled: (full || isPending('book:' + s.id)) ? 'disabled' : null,
            onclick: function () { bookSchedule(s.id); }
          }),
          el('button', {
            class: 'small', type: 'button', text: '加入候补',
            disabled: !full || isPending('wait:' + s.id) ? 'disabled' : null,
            onclick: function () { joinWaitlist(s.id); }
          })
        ])])
      ]);
    });

    panel.appendChild(table(['排班', '医生', '科室', '日期', '时段', '号源', '操作'], rows, '暂无可预约排班'));
    return panel;
  }

  function viewPatientMine() {
    var panel = el('section', { class: 'panel' });
    panel.appendChild(el('h2', { text: '我的预约' }));
    panel.appendChild(el('p', { class: 'hint', text: '查看并管理本人预约记录。' }));

    var rows = state.myAppointments.map(function (a) {
      return el('tr', null, [
        el('td', { text: fmt(a.id) }),
        el('td', { text: fmt(a.scheduleId) }),
        el('td', { text: doctors[a.doctorId] || fmt(a.doctorId) }),
        el('td', { text: fmt(a.date) }),
        el('td', { text: fmt(a.startTime) + ' - ' + fmt(a.endTime) }),
        el('td', null, [statusTag(a.status)]),
        el('td', { text: fmt(a.note) }),
        el('td', null, [el('div', { class: 'row-actions' }, [
          el('button', {
            class: 'danger small', type: 'button', text: '取消预约',
            disabled: (a.status === 'booked' && !isPending('cancel:' + a.id)) ? null : 'disabled',
            onclick: function () { cancelAppointment(a.id); }
          })
        ])])
      ]);
    });

    panel.appendChild(table(['预约', '排班', '医生', '日期', '时段', '状态', '备注', '操作'], rows, '暂无预约记录'));
    return panel;
  }

  function viewPatientWaitlist() {
    var panel = el('section', { class: 'panel' });
    panel.appendChild(el('h2', { text: '候补' }));
    panel.appendChild(el('p', { class: 'hint', text: '满员排班可加入候补，取消后按加入时间自动补位。' }));

    var rows = state.waitlist.map(function (w) {
      return el('tr', null, [
        el('td', { text: fmt(w.id) }),
        el('td', { text: fmt(w.scheduleId) }),
        el('td', { text: fmt(w.position) }),
        el('td', null, [statusTag(w.status)]),
        el('td', { text: fmt(w.joinedAt) })
      ]);
    });

    panel.appendChild(table(['候补记录', '排班', '排队位置', '状态', '加入时间'], rows, '暂无候补记录'));
    return panel;
  }

  /* ---------------- 医生视图 ---------------- */

  function completeAppointment(id, note) {
    if (!note) {
      toast('请填写就诊备注', 'error');
      return Promise.resolve(null);
    }
    return runOnce('complete:' + id, function () {
      return api('POST', '/api/appointments/' + encodeURIComponent(id) + '/complete', { note: note }).then(function () {
        toast('已完成就诊', 'ok');
        return refresh();
      }).catch(function (err) { toast(err.message || '完成就诊失败', 'error'); });
    });
  }

  function viewDoctorSchedules() {
    var panel = el('section', { class: 'panel' });
    panel.appendChild(el('h2', { text: '我的排班' }));
    panel.appendChild(el('p', { class: 'hint', text: '按日期查看本人排班上的预约。' }));

    var dateInput = el('input', { type: 'date', value: state.doctorFilterDate });
    panel.appendChild(el('div', { class: 'filters' }, [
      el('label', { class: 'field' }, ['日期', dateInput]),
      el('button', {
        class: 'primary', type: 'button', text: '查询',
        onclick: function () { state.doctorFilterDate = dateInput.value.trim(); refresh(); }
      }),
      el('button', {
        type: 'button', text: '重置',
        onclick: function () { state.doctorFilterDate = ''; refresh(); }
      })
    ]));

    var rows = state.schedules.filter(s => !state.doctorFilterDate || s.date === state.doctorFilterDate)
      .map(s => el('tr', null, [s.date, s.startTime+' – '+s.endTime, s.bookedCount+' / '+s.capacity,
        state.doctorAppointments.filter(a=>a.scheduleId===s.id && a.status==='booked').map(a=>a.patientId).join('、')||'暂无待诊']
        .map(x=>el('td',{text:x}))));
    panel.appendChild(table(['出诊日期','时段','预约 / 容量','待诊病人'],rows,'暂无排班'));
    return panel;
  }

  function viewDoctorPatients() {
    var panel = el('section', { class: 'panel' });
    panel.appendChild(el('h2', { text: '我的病人' }));
    panel.appendChild(el('p', { class: 'hint', text: '查看本人排班上的病人预约并完成就诊（必须填写备注）。' }));

    var rows = state.doctorAppointments.map(function (a) {
      var noteInput = el('input', { type: 'text', placeholder: '就诊备注（必填）' });
      return el('tr', null, [
        el('td', { text: fmt(a.id) }),
        el('td', { text: fmt(a.patientId) }),
        el('td', { text: fmt(a.scheduleId) }),
        el('td', { text: fmt(a.date) + ' ' + fmt(a.startTime) }),
        el('td', null, [statusTag(a.status)]),
        el('td', null, [a.status==='booked' ? noteInput : fmt(a.note)]),
        el('td', null, [el('div', { class: 'row-actions' }, [
          el('button', {
            class: 'primary small', type: 'button', text: '完成就诊',
            disabled: (a.status === 'booked' && !isPending('complete:' + a.id)) ? null : 'disabled',
            onclick: function () { completeAppointment(a.id, noteInput.value.trim()); }
          })
        ])])
      ]);
    });

    panel.appendChild(table(['预约', '病人', '排班', '时间', '状态', '备注', '操作'], rows, '暂无病人预约'));
    return panel;
  }

  /* ---------------- 管理员视图 ---------------- */

  function createSchedule(form) {
    var payload = {
      doctorId: form.doctorId.value.trim(),
      departmentId: form.departmentId.value.trim(),
      date: form.date.value.trim(),
      startTime: form.startTime.value.trim(),
      endTime: form.endTime.value.trim(),
      capacity: Number(form.capacity.value)
    };
    return runOnce('schedule:create', function () {
      return api('POST', '/api/schedules', payload).then(function () {
        toast('排班创建成功', 'ok');
        return refresh();
      }).catch(function (err) { toast(err.message || '创建排班失败', 'error'); });
    });
  }

  function viewAdminSchedules() {
    var panel = el('section', { class: 'panel' });
    panel.appendChild(el('h2', { text: '排班管理' }));
    panel.appendChild(el('p', { class: 'hint', text: '医生一 d1 · 内科 dept1　　医生二 d2 · 外科 dept2　　容量 1–50 人，科室留空可自动匹配。' }));

    var f = {
      doctorId: el('input', { type: 'text', placeholder: 'd1 或 d2' }),
      departmentId: el('input', { type: 'text', placeholder: 'dept1 或 dept2' }),
      date: el('input', { type: 'date' }),
      startTime: el('input', { type: 'text', placeholder: '09:00' }),
      endTime: el('input', { type: 'text', placeholder: '09:30' }),
      capacity: el('input', { type: 'number', min: '1', max: '50', value: '1' })
    };

    panel.appendChild(el('div', { class: 'filters' }, [
      el('label', { class: 'field' }, ['医生', f.doctorId]),
      el('label', { class: 'field' }, ['科室', f.departmentId]),
      el('label', { class: 'field' }, ['日期', f.date]),
      el('label', { class: 'field' }, ['开始', f.startTime]),
      el('label', { class: 'field' }, ['结束', f.endTime]),
      el('label', { class: 'field' }, ['容量', f.capacity]),
      el('button', {
        class: 'primary', type: 'button', text: '创建排班',
        disabled: isPending('schedule:create') ? 'disabled' : null,
        onclick: function () { createSchedule(f); }
      })
    ]));

    var filterDoctor = choices(doctors,state.filters.doctorId);
    var filterDept = choices(departments,state.filters.departmentId);
    var filterDate = el('input', { type: 'date', value: state.filters.date });
    panel.appendChild(el('div', { class: 'filters' }, [
      el('label', { class: 'field' }, ['筛选医生', filterDoctor]),
      el('label', { class: 'field' }, ['筛选科室', filterDept]),
      el('label', { class: 'field' }, ['筛选日期', filterDate]),
      el('button', {
        class: 'primary', type: 'button', text: '查询',
        onclick: function () {
          state.filters.doctorId = filterDoctor.value.trim();
          state.filters.departmentId = filterDept.value.trim();
          state.filters.date = filterDate.value.trim();
          refresh();
        }
      })
    ]));

    var rows = state.schedules.map(function (s) {
      return el('tr', null, [
        el('td', { text: fmt(s.id) }),
        el('td', { text: ({d1:'医生一 · d1',d2:'医生二 · d2'})[s.doctorId]||fmt(s.doctorId) }),
        el('td', { text: ({dept1:'内科 · dept1',dept2:'外科 · dept2'})[s.departmentId]||fmt(s.departmentId) }),
        el('td', { text: fmt(s.date) }),
        el('td', { text: fmt(s.startTime) + ' - ' + fmt(s.endTime) }),
        el('td', { text: fmt(s.bookedCount) + ' / ' + fmt(s.capacity) })
      ]);
    });

    panel.appendChild(table(['排班', '医生', '科室', '日期', '时段', '号源'], rows, '暂无排班'));
    return panel;
  }

  function viewAdminAppointments() {
    var panel = el('section', { class: 'panel' });
    panel.appendChild(el('h2', { text: '预约总览' }));
    panel.appendChild(el('p', { class: 'hint', text: '查看全部预约，可取消任意预约。' }));

    var rows = state.allAppointments.map(function (a) {
      return el('tr', null, [
        el('td', { text: fmt(a.id) }),
        el('td', { text: fmt(a.patientId) }),
        el('td', { text: doctors[a.doctorId] || fmt(a.doctorId) }),
        el('td', { text: fmt(a.scheduleId) }),
        el('td', { text: fmt(a.date) }),
        el('td', { text: fmt(a.startTime) + ' - ' + fmt(a.endTime) }),
        el('td', null, [statusTag(a.status)]),
        el('td', null, [el('div', { class: 'row-actions' }, [
          el('button', {
            class: 'danger small', type: 'button', text: '取消预约',
            disabled: (a.status === 'booked' && !isPending('cancel:' + a.id)) ? null : 'disabled',
            onclick: function () { cancelAppointment(a.id); }
          })
        ])])
      ]);
    });

    panel.appendChild(table(['预约', '病人', '医生', '排班', '日期', '时段', '状态', '操作'], rows, '暂无预约'));
    return panel;
  }

  function viewAdminStats() {
    var panel = el('section', { class: 'panel' });
    panel.appendChild(el('h2', { text: '统计审计' }));
    panel.appendChild(el('p', { class: 'hint', text: '预约状态统计与关键操作审计记录。' }));

    var s = state.stats || {};
    var cards = [
      ['已预约', s.bookedCount], ['已取消', s.cancelledCount], ['已完成', s.completedCount],
      ['候补中', s.waitingCount], ['排班数', s.scheduleCount]
    ];
    panel.appendChild(el('div', { class: 'stats-grid' }, cards.map(function (c) {
      return el('div', { class: 'stat-card' }, [
        el('div', { class: 'label', text: c[0] }),
        el('div', { class: 'value', text: fmt(c[1]) })
      ]);
    })));

    var rows = state.auditLogs.map(function (log) {
      return el('tr', null, [
        el('td', { text: fmt(log.createdAt || log.at || log.timestamp) }),
        el('td', { text: fmt(log.actorId || log.actor) }),
        el('td', { text: ({'schedule.create':'创建排班','appointment.create':'预约','appointment.cancel':'取消预约','appointment.complete':'完成就诊','waitlist.join':'加入候补','waitlist.promote':'候补转正'})[log.action] || fmt(log.action) }),
        el('td', { text: fmt(log.targetId || log.target || (log.detail && log.detail.waitlistId)) })
      ]);
    });

    panel.appendChild(table(['时间', '操作人', '动作', '对象'], rows, '暂无审计记录'));
    return panel;
  }

  /* ---------------- 渲染入口 ---------------- */

  function render() {
    var root = $('#content');
    if (!root) return;
    clear(root);
    var panel = null;
    if (ROLE === 'patient') {
      if (state.view === 'find') panel = viewPatientFind();
      else if (state.view === 'mine') panel = viewPatientMine();
      else panel = viewPatientWaitlist();
    } else if (ROLE === 'doctor') {
      panel = state.view === 'patients' ? viewDoctorPatients() : viewDoctorSchedules();
    } else if (ROLE === 'admin') {
      if (state.view === 'schedules') panel = viewAdminSchedules();
      else if (state.view === 'appointments') panel = viewAdminAppointments();
      else panel = viewAdminStats();
    }
    if (panel) root.appendChild(panel);
  }

  function init() {
    var items = NAV[ROLE] || [];
    state.view = (items.find(x=>x.id===location.hash.slice(1)) || items[0] || {}).id || null;
    renderNav();
    refresh();
  }

  /* 供页面内联脚本与调试使用的最小入口，不改变既有行为。 */
  window.M7Workbench = {
    refresh: refresh,
    switchView: switchView,
    state: state
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
