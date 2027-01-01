/* src/m9/view.js — 四角色工作台前端 UI 与交互规范（客户端 SPA 视图层） */
(function () {
  'use strict';

  var TOKEN_KEY = 'm9_token';
  var ROLE_KEY = 'm9_role';
  var USER_KEY = 'm9_user';

  var ROLE_HOME = {
    admin: '/admin/dashboard',
    supervisor: '/supervisor/dashboard',
    operator: '/operator/tasks',
    owner: '/owner/dashboard'
  };

  var NAV = {
    admin: [
      { label: '汇总', path: '/admin/dashboard' },
      { label: '仓库', path: '/admin/warehouses' },
      { label: '货主', path: '/admin/owners' },
      { label: 'SKU', path: '/admin/skus' },
      { label: '账号', path: '/admin/accounts' },
      { label: '审计', path: '/admin/audit' }
    ],
    supervisor: [
      { label: '本仓看板', path: '/supervisor/dashboard' },
      { label: '库存批次', path: '/supervisor/inventory' },
      { label: '盘点任务', path: '/supervisor/count-tasks' },
      { label: '过期批次', path: '/supervisor/expired-batches' },
      { label: '审计', path: '/supervisor/audit' },
      { label: '统计', path: '/supervisor/statistics' }
    ],
    owner: [
      { label: '我的库存', path: '/owner/inventory' },
      { label: '我的批次', path: '/owner/batches' },
      { label: '入库计划', path: '/owner/inbound-orders' },
      { label: '出库单', path: '/owner/outbound-orders' },
      { label: '库存流水', path: '/owner/stock-ledger' }
    ],
    operator: []
  };

  var QUEUES = [
    { key: 'receive', title: '待收货/待上架', action: 'receive', actionLabel: '收货' },
    { key: 'pick', title: '待拣货', action: 'pick', actionLabel: '拣货' },
    { key: 'pack', title: '待打包', action: 'pack', actionLabel: '打包' },
    { key: 'ship', title: '待发货', action: 'ship', actionLabel: '发货' },
    { key: 'count', title: '盘点录入', action: 'count', actionLabel: '录入' }
  ];

  var ERROR_TEXT = {
    VALIDATION_ERROR: '输入有误，请检查后重试',
    UNAUTHORIZED: '登录已失效，请重新登录',
    FORBIDDEN: '权限不足',
    NOT_FOUND: '未找到或无权访问',
    INVALID_STATE: '当前状态不允许该操作',
    OVER_RECEIVE: '收货数量超出订单数量',
    CANNOT_CANCEL: '当前状态不可取消',
    BATCH_LOCKED: '批次已被锁定，请刷新后重试'
  };

  var state = {
    token: null,
    role: null,
    user: null,
    route: null,
    view: null,
    toastTimer: null
  };

  /* ---------------- 基础工具 ---------------- */

  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        var v = attrs[k];
        if (v === null || v === undefined || v === false) return;
        if (k === 'class') node.className = v;
        else if (k === 'text') node.textContent = v;
        else if (k === 'html') node.innerHTML = v;
        else if (k === 'style' && typeof v === 'object') {
          Object.keys(v).forEach(function (sk) { node.style[sk] = v[sk]; });
        } else if (k.indexOf('on') === 0 && typeof v === 'function') {
          node.addEventListener(k.slice(2).toLowerCase(), v);
        } else if (k === 'dataset' && typeof v === 'object') {
          Object.keys(v).forEach(function (dk) { node.dataset[dk] = v[dk]; });
        } else {
          node.setAttribute(k, v === true ? '' : String(v));
        }
      });
    }
    if (children !== undefined && children !== null) {
      var list = Array.isArray(children) ? children : [children];
      list.forEach(function (c) {
        if (c === null || c === undefined || c === false) return;
        if (typeof c === 'string' || typeof c === 'number') {
          node.appendChild(document.createTextNode(String(c)));
        } else {
          node.appendChild(c);
        }
      });
    }
    return node;
  }

  function clear(node) {
    while (node && node.firstChild) node.removeChild(node.firstChild);
  }

  function fmtNum(v) {
    if (v === null || v === undefined || v === '') return '0';
    var n = Number(v);
    if (isNaN(n)) return String(v);
    return String(n);
  }

  function fmtDate(v) {
    if (!v) return '-';
    var s = String(v);
    var m = s.match(/^(\d{4}-\d{2}-\d{2})/);
    return m ? m[1] : s;
  }

  function fmtTime(v) {
    if (!v) return '-';
    var s = String(v);
    return s.replace('T', ' ').replace(/\.\d+Z?$/, '').replace(/Z$/, '');
  }

  function todayStr() {
    var d = new Date();
    var mm = String(d.getMonth() + 1).padStart(2, '0');
    var dd = String(d.getDate()).padStart(2, '0');
    return d.getFullYear() + '-' + mm + '-' + dd;
  }

  function toast(msg, kind) {
    var host = document.getElementById('toast-host');
    if (!host) return;
    clear(host);
    var t = el('div', {
      class: 'toast ' + (kind === 'error' ? 'toast-error' : 'toast-success'),
      role: 'status',
      text: msg
    });
    host.appendChild(t);
    if (state.toastTimer) clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(function () { clear(host); }, 4000);
  }

  /* ---------------- 会话 ---------------- */

  function loadSession() {
    try {
      state.token = localStorage.getItem(TOKEN_KEY);
      state.role = localStorage.getItem(ROLE_KEY);
      var u = localStorage.getItem(USER_KEY);
      state.user = u ? JSON.parse(u) : null;
    } catch (e) {
      state.token = null; state.role = null; state.user = null;
    }
  }

  function saveSession(token, role, user) {
    state.token = token;
    state.role = role;
    state.user = user || null;
    try {
      localStorage.setItem(TOKEN_KEY, token || '');
      localStorage.setItem(ROLE_KEY, role || '');
      localStorage.setItem(USER_KEY, JSON.stringify(user || null));
    } catch (e) { /* ignore */ }
  }

  function clearSession() {
    state.token = null;
    state.role = null;
    state.user = null;
    try {
      localStorage.removeItem(TOKEN_KEY);
      localStorage.removeItem(ROLE_KEY);
      localStorage.removeItem(USER_KEY);
    } catch (e) { /* ignore */ }
  }

  function normalizeRole(r) {
    var s = String(r || '').toLowerCase();
    if (s === 'admin' || s === 'administrator') return 'admin';
    if (s === 'supervisor' || s === 'manager') return 'supervisor';
    if (s === 'operator' || s === 'warehouse_operator' || s === 'warehouse-operator') return 'operator';
    if (s === 'owner' || s === 'cargo_owner') return 'owner';
    return s;
  }

  /* ---------------- 请求封装 ---------------- */

  function api(method, path, body, opts) {
    opts = opts || {};
    var headers = { 'Accept': 'application/json' };
    if (state.token) headers['Authorization'] = 'Bearer ' + state.token;
    var init = { method: method, headers: headers };
    if (body !== undefined && body !== null) {
      headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
    return fetch(path, init).then(function (res) {
      return res.text().then(function (txt) {
        var data = null;
        if (txt) {
          try { data = JSON.parse(txt); } catch (e) { data = null; }
        }
        if (res.status === 401) {
          clearSession();
          if (!opts.noRedirect) {
            navigate('/login', true);
            toast('登录已失效，请重新登录', 'error');
          }
          var err401 = new Error('UNAUTHORIZED');
          err401.code = 'UNAUTHORIZED';
          err401.status = 401;
          throw err401;
        }
        if (res.status < 200 || res.status >= 300) {
          var code = (data && data.code) || ('HTTP_' + res.status);
          var message = (data && data.message) || ERROR_TEXT[code] || '请求失败';
          var err = new Error(message);
          err.code = code;
          err.status = res.status;
          err.payload = data;
          throw err;
        }
        return data;
      });
    }, function (netErr) {
      var err = new Error('网络异常，请稍后重试');
      err.code = 'NETWORK_ERROR';
      err.status = 0;
      err.network = true;
      throw err;
    });
  }

  function friendlyError(err) {
    if (!err) return '加载失败';
    if (err.code && ERROR_TEXT[err.code]) return ERROR_TEXT[err.code];
    if (err.status === 403) return '权限不足';
    if (err.status === 404) return '未找到或无权访问';
    if (err.status === 409) return err.message || '当前状态不允许该操作';
    if (err.status >= 500) return '服务异常，请稍后重试';
    return err.message || '加载失败';
  }

  /* ---------------- 路由 ---------------- */

  function navigate(path, replace) {
    if (replace) history.replaceState({}, '', path);
    else history.pushState({}, '', path);
    render();
  }

  function parseRoute(pathname) {
    var p = pathname || '/';
    if (p === '/' || p === '') return { name: 'login' };
    if (p === '/login') return { name: 'login' };
    var m;
    if ((m = p.match(/^\/admin\/dashboard$/))) return { name: 'admin-dashboard' };
    if ((m = p.match(/^\/admin\/warehouses$/))) return { name: 'admin-warehouses' };
    if ((m = p.match(/^\/admin\/owners$/))) return { name: 'admin-owners' };
    if ((m = p.match(/^\/admin\/skus$/))) return { name: 'admin-skus' };
    if ((m = p.match(/^\/admin\/accounts$/))) return { name: 'admin-accounts' };
    if ((m = p.match(/^\/admin\/audit$/))) return { name: 'admin-audit' };
    if ((m = p.match(/^\/supervisor\/dashboard$/))) return { name: 'supervisor-dashboard' };
    if ((m = p.match(/^\/supervisor\/inventory$/))) return { name: 'supervisor-inventory' };
    if ((m = p.match(/^\/supervisor\/count-tasks$/))) return { name: 'supervisor-count-tasks' };
    if ((m = p.match(/^\/supervisor\/count-tasks\/([^/]+)$/))) return { name: 'supervisor-count-task-detail', id: decodeURIComponent(m[1]) };
    if ((m = p.match(/^\/supervisor\/expired-batches$/))) return { name: 'supervisor-expired-batches' };
    if ((m = p.match(/^\/supervisor\/audit$/))) return { name: 'supervisor-audit' };
    if ((m = p.match(/^\/supervisor\/statistics$/))) return { name: 'supervisor-statistics' };
    if ((m = p.match(/^\/operator\/tasks$/))) return { name: 'operator-tasks' };
    if ((m = p.match(/^\/owner\/dashboard$/))) return { name: 'owner-dashboard' };
    if ((m = p.match(/^\/owner\/inventory$/))) return { name: 'owner-inventory' };
    if ((m = p.match(/^\/owner\/batches$/))) return { name: 'owner-batches' };
    if ((m = p.match(/^\/owner\/inbound-orders$/))) return { name: 'owner-inbound-orders' };
    if ((m = p.match(/^\/owner\/outbound-orders$/))) return { name: 'owner-outbound-orders' };
    if ((m = p.match(/^\/owner\/outbound-orders\/([^/]+)$/))) return { name: 'owner-outbound-order-detail', id: decodeURIComponent(m[1]) };
    if ((m = p.match(/^\/owner\/stock-ledger$/))) return { name: 'owner-stock-ledger' };
    return { name: 'not-found' };
  }

  function routeRole(route) {
    if (!route) return null;
    if (route.name.indexOf('admin-') === 0) return 'admin';
    if (route.name.indexOf('supervisor-') === 0) return 'supervisor';
    if (route.name.indexOf('operator-') === 0) return 'operator';
    if (route.name.indexOf('owner-') === 0) return 'owner';
    return null;
  }

  /* ---------------- 布局 ---------------- */

  function buildShell(route) {
    var app = document.getElementById('app');
    clear(app);

    var role = state.role;
    var navItems = NAV[role] || [];

    var header = el('header', { class: 'app-header' }, [
      el('div', { class: 'brand', text: 'M9 仓储工作台' }),
      el('div', { class: 'header-right' }, [
        el('span', { class: 'user-chip', text: (state.user && (state.user.username || state.user.name)) || role || '' }),
        el('button', {
          class: 'btn btn-ghost',
          type: 'button',
          text: '退出',
          onclick: function () {
            clearSession();
            navigate('/login', true);
          }
        })
      ])
    ]);

    var nav = el('nav', { 'aria-label': '主导航', class: 'main-nav' });
    navItems.forEach(function (item) {
      var active = route && route.name && (
        (item.path === '/admin/dashboard' && route.name === 'admin-dashboard') ||
        (item.path === '/supervisor/dashboard' && route.name === 'supervisor-dashboard') ||
        (item.path === '/owner/dashboard' && route.name === 'owner-dashboard') ||
        (item.path !== '/admin/dashboard' && item.path !== '/supervisor/dashboard' && item.path !== '/owner/dashboard' &&
          (route.name === item.path.replace(/^\//, '').replace(/\//g, '-') ||
            (item.path === '/supervisor/count-tasks' && route.name === 'supervisor-count-task-detail') ||
            (item.path === '/owner/outbound-orders' && route.name === 'owner-outbound-order-detail')))
      );
      nav.appendChild(el('a', {
        class: 'nav-link' + (active ? ' active' : ''),
        href: item.path,
        text: item.label,
        onclick: function (ev) {
          ev.preventDefault();
          navigate(item.path);
        }
      }));
    });

    var main = el('main', { class: 'app-main', id: 'main-content' });
    var toastHost = el('div', { id: 'toast-host', class: 'toast-host' });

    app.appendChild(header);
    if (navItems.length) app.appendChild(nav);
    app.appendChild(main);
    app.appendChild(toastHost);

    return main;
  }

  function setTitle(main, text) {
    main.appendChild(el('h1', { class: 'page-title', text: text }));
  }

  function filterBar(onSubmit, fields) {
    var form = el('form', { class: 'filter-bar', role: 'search' });
    form.appendChild(el('span', { class: 'filter-label', text: '筛选' }));
    (fields || []).forEach(function (f) {
      var input = el('input', {
        class: 'input',
        type: f.type || 'text',
        name: f.name,
        placeholder: f.placeholder || f.name,
        'aria-label': f.placeholder || f.name
      });
      if (f.value) input.value = f.value;
      form.appendChild(input);
    });
    form.appendChild(el('button', { class: 'btn btn-primary', type: 'submit', text: '查询' }));
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      var values = {};
      Array.prototype.forEach.call(form.querySelectorAll('input'), function (i) {
        if (i.value) values[i.name] = i.value;
      });
      onSubmit(values);
    });
    return form;
  }

  function asyncContainer() {
    return el('div', { class: 'async-container' });
  }

  function renderLoading(container) {
    clear(container);
    container.setAttribute('aria-busy', 'true');
    container.appendChild(el('div', { class: 'state-loading', text: '加载中' }));
  }

  function renderEmpty(container, text) {
    clear(container);
    container.removeAttribute('aria-busy');
    container.appendChild(el('div', { class: 'state-empty', text: text || '暂无数据' }));
  }

  function renderError(container, message, retry) {
    clear(container);
    container.removeAttribute('aria-busy');
    var box = el('div', { class: 'state-error' }, [
      el('span', { text: '加载失败' }),
      el('span', { class: 'state-error-msg', text: message || '' })
    ]);
    if (retry) {
      box.appendChild(el('button', {
        class: 'btn btn-primary',
        type: 'button',
        text: '重试',
        onclick: retry
      }));
    }
    container.appendChild(box);
  }

  /* ---------------- 模态 ---------------- */

  function openModal(model, onConfirm) {
    var overlay = el('div', { class: 'modal-overlay' });
    var dialog = el('div', {
      class: 'modal',
      role: 'dialog',
      'aria-modal': 'true',
      'aria-label': model.title
    });

    dialog.appendChild(el('h2', { class: 'modal-title', text: model.title }));

    var body = el('div', { class: 'modal-body' });
    (model.bodyLines || []).forEach(function (line) {
      body.appendChild(el('p', { class: 'modal-line', text: line }));
    });

    var reasonInput = null;
    var reasonError = null;
    if (model.requiresReason) {
      reasonInput = el('textarea', {
        class: 'input modal-reason',
        rows: '3',
        placeholder: '请填写驳回理由',
        'aria-label': '驳回理由'
      });
      reasonError = el('div', { class: 'field-error', text: '请填写驳回理由' });
      reasonError.style.display = 'none';
      body.appendChild(reasonInput);
      body.appendChild(reasonError);
    }
    dialog.appendChild(body);

    var confirmBtn = el('button', {
      class: 'btn ' + (model.danger ? 'btn-danger' : 'btn-primary'),
      type: 'button',
      text: model.confirmLabel || '确认'
    });
    var cancelBtn = el('button', {
      class: 'btn btn-ghost',
      type: 'button',
      text: model.cancelLabel || '取消'
    });

    var submitting = false;

    function close() {
      if (overlay.parentNode) overlay.parentNode.removeChild(overlay);
    }

    function validateReason() {
      if (!model.requiresReason) return true;
      var ok = reasonInput && reasonInput.value.trim().length > 0;
      if (reasonError) reasonError.style.display = ok ? 'none' : 'block';
      confirmBtn.disabled = submitting || !ok;
      return ok;
    }

    if (model.requiresReason) {
      confirmBtn.disabled = true;
      reasonInput.addEventListener('input', validateReason);
    }

    cancelBtn.addEventListener('click', function () {
      if (submitting) return;
      close();
    });

    confirmBtn.addEventListener('click', function () {
      if (submitting) return;
      if (model.requiresReason && !validateReason()) return;
      submitting = true;
      confirmBtn.disabled = true;
      cancelBtn.disabled = true;
      var payload = model.requiresReason ? { reason: reasonInput.value.trim() } : undefined;
      Promise.resolve(onConfirm(payload)).then(function () {
        close();
      }, function () {
        submitting = false;
        cancelBtn.disabled = false;
        validateReason();
      });
    });

    dialog.appendChild(el('div', { class: 'modal-actions' }, [cancelBtn, confirmBtn]));
    overlay.appendChild(dialog);
    document.body.appendChild(overlay);
    if (reasonInput) reasonInput.focus();
    else confirmBtn.focus();
  }

  /* ---------------- 登录页 ---------------- */

  function renderLogin() {
    var app = document.getElementById('app');
    clear(app);
    var wrap = el('div', { class: 'login-wrap' });
    var card = el('div', { class: 'login-card' });
    card.appendChild(el('h1', { class: 'page-title', text: '登录' }));

    var form = el('form', { class: 'login-form' });
    var userInput = el('input', { class: 'input', name: 'username', placeholder: '用户名', 'aria-label': '用户名', autocomplete: 'username' });
    var passInput = el('input', { class: 'input', name: 'password', type: 'password', placeholder: '密码', 'aria-label': '密码', autocomplete: 'current-password' });
    var errBox = el('div', { class: 'field-error', role: 'alert' });
    errBox.style.display = 'none';
    var submitBtn = el('button', { class: 'btn btn-primary', type: 'submit', text: '登录' });

    form.appendChild(userInput);
    form.appendChild(passInput);
    form.appendChild(errBox);
    form.appendChild(submitBtn);

    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      errBox.style.display = 'none';
      submitBtn.disabled = true;
      api('POST', '/api/session', {
        username: userInput.value.trim(),
        password: passInput.value
      }, { noRedirect: true }).then(function (data) {
        var token = data && (data.token || (data.data && data.data.token));
        var user = data && (data.user || (data.data && data.data.user));
        var role = normalizeRole(user && user.role);
        if (!token || !role) {
          throw new Error('登录响应缺少必要字段');
        }
        saveSession(token, role, user);
        var home = ROLE_HOME[role] || '/login';
        navigate(home, true);
      }).catch(function (err) {
        submitBtn.disabled = false;
        errBox.textContent = (err && err.message) || '登录失败';
        errBox.style.display = 'block';
      });
    });

    card.appendChild(form);
    wrap.appendChild(card);
    app.appendChild(wrap);
  }

  /* ---------------- 通用列表页 ---------------- */

  function renderListPage(main, opts) {
    setTitle(main, opts.title);
    var container = asyncContainer();
    main.appendChild(container);

    var currentFilters = {};
    var bar = filterBar(function (values) {
      currentFilters = values;
      load();
    }, opts.filters || []);
    main.insertBefore(bar, container);

    function load() {
      renderLoading(container);
      var qs = [];
      qs.push('page=1');
      qs.push('pageSize=50');
      Object.keys(currentFilters).forEach(function (k) {
        qs.push(encodeURIComponent(k) + '=' + encodeURIComponent(currentFilters[k]));
      });
      api('GET', opts.endpoint + '?' + qs.join('&')).then(function (data) {
        var items = (data && (data.items || (data.data && data.data.items))) || [];
        if (!items.length) {
          renderEmpty(container);
          return;
        }
        clear(container);
        container.removeAttribute('aria-busy');
        container.appendChild(opts.render(items, data));
      }).catch(function (err) {
        renderError(container, friendlyError(err), load);
      });
    }

    load();
  }

  /* ---------------- 批次表 ---------------- */

  function isExpired(batch) {
    if (batch.expired === true) return true;
    if (batch.expired === false) return false;
    if (String(batch.status || '').toLowerCase() === 'expired') return true;
    var exp = batch.expiryDate || batch.expiry_date;
    if (exp) {
      var d = fmtDate(exp);
      return d < todayStr();
    }
    return false;
  }

  function batchLabel(batch) {
    return batch.batchNo || batch.batch_no || batch.batchLabel || batch.batchId || batch.id || '-';
  }

  function sortBatches(items) {
    return items.slice().sort(function (a, b) {
      var ea = fmtDate(a.expiryDate || a.expiry_date);
      var eb = fmtDate(b.expiryDate || b.expiry_date);
      if (ea < eb) return -1;
      if (ea > eb) return 1;
      var ia = String(a.batchId || a.id || '');
      var ib = String(b.batchId || b.id || '');
      return ia < ib ? -1 : ia > ib ? 1 : 0;
    });
  }

  function renderBatchTable(items) {
    var sorted = sortBatches(items);
    var table = el('table', { class: 'data-table batch-table' });
    var thead = el('thead', {}, el('tr', {}, [
      el('th', { text: '到期日' }),
      el('th', { text: '批次' }),
      el('th', { text: '库位' }),
      el('th', { class: 'num', text: '数量' }),
      el('th', { class: 'num', text: '锁定量' }),
      el('th', { class: 'num', text: '可用量' }),
      el('th', { text: '状态' })
    ]));
    table.appendChild(thead);

    var tbody = el('tbody');
    sorted.forEach(function (b) {
      var expired = isExpired(b);
      var qty = b.quantity !== undefined ? b.quantity : b.qty;
      var locked = b.lockedQuantity !== undefined ? b.lockedQuantity : (b.locked !== undefined ? b.locked : 0);
      var avail = b.availableQuantity !== undefined ? b.availableQuantity : (b.available !== undefined ? b.available : (Number(qty || 0) - Number(locked || 0)));
      var statusText = expired ? '过期' : (b.status || '正常');
      var statusCell = expired
        ? el('span', { class: 'tag tag-expired', text: '过期' })
        : el('span', { class: 'tag tag-neutral', text: statusText });

      tbody.appendChild(el('tr', {}, [
        el('td', { text: fmtDate(b.expiryDate || b.expiry_date) }),
        el('td', { text: batchLabel(b) }),
        el('td', { text: b.location || b.locationCode || '-' }),
        el('td', { class: 'num', text: fmtNum(qty) }),
        el('td', { class: 'num', text: fmtNum(locked) }),
        el('td', { class: 'num', text: fmtNum(avail) }),
        el('td', {}, statusCell)
      ]));
    });
    table.appendChild(tbody);

    return el('div', { class: 'table-wrap' }, table);
  }

  /* ---------------- 出库单详情 ---------------- */

  function canRetryAllocate(order) {
    var status = String(order.status || '').toLowerCase();
    var qty = Number(order.quantity || 0);
    var allocated = Number(order.allocatedQuantity !== undefined ? order.allocatedQuantity : (order.allocated_quantity || 0));
    var unallocated = order.unallocatedQuantity !== undefined
      ? Number(order.unallocatedQuantity)
      : qty - allocated;
    if (status === 'partially_allocated') return true;
    if (status === 'created' && unallocated > 0) return true;
    return false;
  }

  function renderOutboundDetail(main, id) {
    setTitle(main, '出库单详情');
    var container = asyncContainer();
    main.appendChild(container);

    function load() {
      renderLoading(container);
      api('GET', '/api/outbound-orders/' + encodeURIComponent(id)).then(function (data) {
        var order = (data && (data.data || data)) || {};
        clear(container);
        container.removeAttribute('aria-busy');

        var qty = Number(order.quantity || 0);
        var allocated = Number(order.allocatedQuantity !== undefined ? order.allocatedQuantity : (order.allocated_quantity || 0));
        var unallocated = order.unallocatedQuantity !== undefined ? Number(order.unallocatedQuantity) : (qty - allocated);

        var summary = el('div', { class: 'detail-summary' }, [
          el('div', { class: 'detail-row' }, [
            el('span', { class: 'detail-label', text: '订单号' }),
            el('span', { class: 'detail-value', text: order.orderNo || order.order_no || order.id || id })
          ]),
          el('div', { class: 'detail-row' }, [
            el('span', { class: 'detail-label', text: '状态' }),
            el('span', { class: 'detail-value', text: order.status || '-' })
          ]),
          el('div', { class: 'detail-row' }, [
            el('span', { class: 'detail-label', text: '分配情况' }),
            el('span', { class: 'detail-value', text: '已分配 ' + fmtNum(allocated) + ' / 未分配 ' + fmtNum(unallocated) })
          ])
        ]);
        container.appendChild(summary);

        var allocations = (order.allocations || []).slice().sort(function (a, b) {
          var ea = fmtDate(a.expiryDate || a.expiry_date);
          var eb = fmtDate(b.expiryDate || b.expiry_date);
          if (ea < eb) return -1;
          if (ea > eb) return 1;
          var ia = String(a.batchId || a.id || '');
          var ib = String(b.batchId || b.id || '');
          return ia < ib ? -1 : ia > ib ? 1 : 0;
        });

        if (allocations.length) {
          var table = el('table', { class: 'data-table allocation-table' });
          table.appendChild(el('thead', {}, el('tr', {}, [
            el('th', { text: '到期日' }),
            el('th', { text: '批次' }),
            el('th', { text: '库位' }),
            el('th', { class: 'num', text: '数量' })
          ])));
          var tbody = el('tbody');
          allocations.forEach(function (a) {
            tbody.appendChild(el('tr', {}, [
              el('td', { text: fmtDate(a.expiryDate || a.expiry_date) }),
              el('td', { text: batchLabel(a) }),
              el('td', { text: a.location || a.locationCode || '-' }),
              el('td', { class: 'num', text: fmtNum(a.quantity !== undefined ? a.quantity : a.qty) })
            ]));
          });
          table.appendChild(tbody);
          container.appendChild(el('div', { class: 'table-wrap' }, table));
        } else {
          container.appendChild(el('div', { class: 'state-empty', text: '暂无数据' }));
        }

        var actions = el('div', { class: 'detail-actions' });
        if (canRetryAllocate(order)) {
          actions.appendChild(el('button', {
            class: 'btn btn-primary',
            type: 'button',
            text: '重试分配',
            onclick: function () {
              api('POST', '/api/outbound-orders/' + encodeURIComponent(id) + '/allocate', {}).then(function () {
                toast('分配成功');
                load();
              }).catch(function (err) {
                if (err && err.status === 409) {
                  toast(friendlyError(err), 'error');
                  load();
                } else {
                  toast(friendlyError(err), 'error');
                }
              });
            }
          }));
        }
        actions.appendChild(el('button', {
          class: 'btn btn-ghost',
          type: 'button',
          text: '返回列表',
          onclick: function () { navigate('/owner/outbound-orders'); }
        }));
        container.appendChild(actions);
      }).catch(function (err) {
        renderError(container, friendlyError(err), load);
      });
    }

    load();
  }

  /* ---------------- 仓管员任务队列 ---------------- */

  function renderOperatorTasks(main) {
    setTitle(main, '任务队列');
    var container = asyncContainer();
    main.appendChild(container);

    var queueData = {
      receive: [],
      pick: [],
      pack: [],
      ship: [],
      count: []
    };

    function taskRow(task, queue) {
      var refNo = task.refNo || task.orderNo || task.batchNo || task.id || '-';
      var sku = task.sku || task.skuCode || '-';
      var qty = task.quantity !== undefined ? task.quantity : task.qty;
      var location = task.location || task.locationCode || '-';
      var time = task.time || task.createdAt || task.updatedAt || '-';
      var actionLabel = task.actionLabel || queue.actionLabel;

      var btn = el('button', {
        class: 'btn btn-primary btn-sm',
        type: 'button',
        text: actionLabel,
        onclick: function () { handleAction(task, queue); }
      });

      return el('tr', { class: 'task-row' }, [
        el('td', { text: refNo }),
        el('td', { text: sku }),
        el('td', { class: 'num', text: fmtNum(qty) }),
        el('td', { text: location }),
        el('td', { text: fmtTime(time) }),
        el('td', {}, btn)
      ]);
    }

    function handleAction(task, queue) {
      if (queue.key === 'pick') {
        openModal({
          title: '确认拣货',
          bodyLines: [
            '订单号：' + (task.refNo || task.orderNo || task.id || '-'),
            'SKU：' + (task.sku || task.skuCode || '-'),
            '数量：' + fmtNum(task.quantity !== undefined ? task.quantity : task.qty),
            '库位：' + (task.location || task.locationCode || '-')
          ],
          confirmLabel: '确认拣货',
          cancelLabel: '取消',
          danger: false,
          requiresReason: false
        }, function () {
          return api('POST', '/api/outbound-orders/' + encodeURIComponent(task.id) + '/pick', {}).then(function () {
            toast('拣货成功');
            load();
          }).catch(function (err) {
            toast(friendlyError(err), 'error');
            if (err && err.status === 409) load();
            throw err;
          });
        });
        return;
      }
      if (queue.key === 'pack') {
        api('POST', '/api/outbound-orders/' + encodeURIComponent(task.id) + '/pack', {}).then(function () {
          toast('打包成功');
          load();
        }).catch(function (err) {
          toast(friendlyError(err), 'error');
          if (err && err.status === 409) load();
        });
        return;
      }
      if (queue.key === 'ship') {
        var allocations = task.allocations || [];
        var allocTotal = allocations.reduce(function (s, a) {
          return s + Number(a.quantity !== undefined ? a.quantity : (a.qty || 0));
        }, 0);
        if (!allocations.length && task.allocatedQuantity !== undefined) {
          allocTotal = Number(task.allocatedQuantity || 0);
        }
        openModal({
          title: '确认发货',
          bodyLines: [
            '订单号：' + (task.refNo || task.orderNo || task.id || '-'),
            '批次数量：' + allocations.length + ' 个批次，合计 ' + fmtNum(allocTotal)
          ],
          confirmLabel: '确认发货',
          cancelLabel: '取消',
          danger: false,
          requiresReason: false
        }, function () {
          return api('POST', '/api/outbound-orders/' + encodeURIComponent(task.id) + '/ship', {}).then(function () {
            toast('发货成功');
            load();
          }).catch(function (err) {
            toast(friendlyError(err), 'error');
            if (err && err.status === 409) load();
            throw err;
          });
        });
        return;
      }
      if (queue.key === 'receive') {
        api('POST', '/api/inbound-orders/' + encodeURIComponent(task.id) + '/receive', {}).then(function () {
          toast('收货成功');
          load();
        }).catch(function (err) {
          toast(friendlyError(err), 'error');
          if (err && err.status === 409) load();
        });
        return;
      }
      if (queue.key === 'count') {
        navigate('/supervisor/count-tasks/' + encodeURIComponent(task.id));
      }
    }

    function renderQueues() {
      clear(container);
      container.removeAttribute('aria-busy');

      QUEUES.forEach(function (queue) {
        var items = queueData[queue.key] || [];
        var section = el('section', { class: 'queue-section', 'data-queue': queue.key });
        var header = el('div', { class: 'queue-header' }, [
          el('h2', { class: 'queue-title', text: queue.title }),
          el('span', { class: 'queue-count', text: String(items.length) })
        ]);
        section.appendChild(header);

        if (!items.length) {
          section.appendChild(el('div', { class: 'state-empty', text: '暂无数据' }));
        } else {
          var table = el('table', { class: 'data-table task-table' });
          table.appendChild(el('thead', {}, el('tr', {}, [
            el('th', { text: '订单/批次' }),
            el('th', { text: 'SKU' }),
            el('th', { class: 'num', text: '数量' }),
            el('th', { text: '库位' }),
            el('th', { text: '时间' }),
            el('th', { text: '操作' })
          ])));
          var tbody = el('tbody');
          items.forEach(function (t) { tbody.appendChild(taskRow(t, queue)); });
          table.appendChild(tbody);
          section.appendChild(el('div', { class: 'table-wrap' }, table));
        }
        container.appendChild(section);
      });
    }

    function load() {
      renderLoading(container);
      var requests = [
        api('GET', '/api/inbound-orders?status=created&page=1&pageSize=50').catch(function () { return { items: [] }; }),
        api('GET', '/api/outbound-orders?status=allocated&page=1&pageSize=50').catch(function () { return { items: [] }; }),
        api('GET', '/api/outbound-orders?status=picked&page=1&pageSize=50').catch(function () { return { items: [] }; }),
        api('GET', '/api/outbound-orders?status=packed&page=1&pageSize=50').catch(function () { return { items: [] }; }),
        api('GET', '/api/count-tasks?status=counting&page=1&pageSize=50').catch(function () { return { items: [] }; })
      ];
      Promise.all(requests).then(function (results) {
        function itemsOf(r) { return (r && (r.items || (r.data && r.data.items))) || []; }
        queueData.receive = itemsOf(results[0]).map(function (o) {
          return {
            id: o.id, refNo: o.orderNo || o.order_no || o.id, sku: o.sku || o.skuCode,
            quantity: o.quantity, location: o.location || o.locationCode,
            time: o.createdAt || o.updatedAt, actionLabel: '收货'
          };
        });
        queueData.pick = itemsOf(results[1]).map(function (o) {
          return {
            id: o.id, refNo: o.orderNo || o.order_no || o.id, sku: o.sku || o.skuCode,
            quantity: o.quantity, location: o.location || o.locationCode,
            time: o.createdAt || o.updatedAt, actionLabel: '拣货'
          };
        });
        queueData.pack = itemsOf(results[2]).map(function (o) {
          return {
            id: o.id, refNo: o.orderNo || o.order_no || o.id, sku: o.sku || o.skuCode,
            quantity: o.quantity, location: o.location || o.locationCode,
            time: o.createdAt || o.updatedAt, actionLabel: '打包'
          };
        });
        queueData.ship = itemsOf(results[3]).map(function (o) {
          return {
            id: o.id, refNo: o.orderNo || o.order_no || o.id, sku: o.sku || o.skuCode,
            quantity: o.quantity, location: o.location || o.locationCode,
            time: o.createdAt || o.updatedAt, actionLabel: '发货',
            allocations: o.allocations || [], allocatedQuantity: o.allocatedQuantity
          };
        });
        queueData.count = itemsOf(results[4]).map(function (c) {
          return {
            id: c.id, refNo: c.taskNo || c.batchNo || c.id, sku: c.sku || c.skuCode,
            quantity: c.snapshotQuantity !== undefined ? c.snapshotQuantity : c.quantity,
            location: c.location || c.locationCode,
            time: c.createdAt || c.updatedAt, actionLabel: '录入'
          };
        });
        renderQueues();
      }).catch(function (err) {
        renderError(container, friendlyError(err), load);
      });
    }

    load();
  }

  /* ---------------- 盘点任务 ---------------- */

  function renderCountTasks(main) {
    setTitle(main, '盘点任务');
    var container = asyncContainer();
    main.appendChild(container);

    function load() {
      renderLoading(container);
      api('GET', '/api/count-tasks?page=1&pageSize=50').then(function (data) {
        var items = (data && (data.items || (data.data && data.data.items))) || [];
        if (!items.length) { renderEmpty(container); return; }
        clear(container);
        container.removeAttribute('aria-busy');
        var grid = el('div', { class: 'card-grid' });
        items.forEach(function (t) {
          var status = String(t.status || '');
          var diff = t.difference !== undefined ? t.difference : (Number(t.countedQuantity || 0) - Number(t.snapshotQuantity || 0));
          var card = el('div', { class: 'card count-card' }, [
            el('div', { class: 'card-title', text: t.taskNo || t.batchNo || t.id || '-' }),
            el('div', { class: 'card-row' }, [
              el('span', { class: 'detail-label', text: '状态' }),
              el('span', { class: 'detail-value', text: status === 'review' ? '待审批' : status })
            ]),
            el('div', { class: 'card-row' }, [
              el('span', { class: 'detail-label', text: '差异' }),
              el('span', {
                class: 'detail-value',
                style: { color: diff > 0 ? '#1F8A4C' : diff < 0 ? '#C0392B' : '#6B7280' },
                text: fmtNum(diff)
              })
            ]),
            el('button', {
              class: 'btn btn-primary btn-sm',
              type: 'button',
              text: '查看详情',
              onclick: function () { navigate('/supervisor/count-tasks/' + encodeURIComponent(t.id)); }
            })
          ]);
          grid.appendChild(card);
        });
        container.appendChild(grid);
      }).catch(function (err) {
        renderError(container, friendlyError(err), load);
      });
    }

    load();
  }

  function renderCountTaskDetail(main, id) {
    setTitle(main, '盘点任务详情');
    var container = asyncContainer();
    main.appendChild(container);

    function load() {
      renderLoading(container);
      api('GET', '/api/count-tasks/' + encodeURIComponent(id)).then(function (data) {
        var t = (data && (data.data || data)) || {};
        clear(container);
        container.removeAttribute('aria-busy');

        var snapshot = Number(t.snapshotQuantity || 0);
        var counted = Number(t.countedQuantity || 0);
        var diff = t.difference !== undefined ? Number(t.difference) : (counted - snapshot);

        container.appendChild(el('div', { class: 'detail-summary' }, [
          el('div', { class: 'detail-row' }, [
            el('span', { class: 'detail-label', text: '快照数量' }),
            el('span', { class: 'detail-value', text: fmtNum(snapshot) })
          ]),
          el('div', { class: 'detail-row' }, [
            el('span', { class: 'detail-label', text: '盘点数量' }),
            el('span', { class: 'detail-value', text: fmtNum(counted) })
          ]),
          el('div', { class: 'detail-row' }, [
            el('span', { class: 'detail-label', text: '差异' }),
            el('span', {
              class: 'detail-value',
              style: { color: diff > 0 ? '#1F8A4C' : diff < 0 ? '#C0392B' : '#6B7280' },
              text: fmtNum(diff)
            })
          ])
        ]));

        var actions = el('div', { class: 'detail-actions' });
        actions.appendChild(el('button', {
          class: 'btn btn-primary',
          type: 'button',
          text: '审批通过',
          onclick: function () {
            api('POST', '/api/count-tasks/' + encodeURIComponent(id) + '/approve', {}).then(function () {
              toast('审批通过');
              load();
            }).catch(function (err) {
              if (err && err.status === 409) {
                toast('该任务已被处理', 'error');
                load();
              } else {
                toast(friendlyError(err), 'error');
              }
            });
          }
        }));
        actions.appendChild(el('button', {
          class: 'btn btn-danger',
          type: 'button',
          text: '驳回',
          onclick: function () {
            openModal({
              title: '驳回盘点任务',
              bodyLines: ['请填写驳回理由'],
              confirmLabel: '确认驳回',
              cancelLabel: '取消',
              danger: true,
              requiresReason: true
            }, function (payload) {
              return api('POST', '/api/count-tasks/' + encodeURIComponent(id) + '/reject', payload).then(function () {
                toast('已驳回');
                load();
              }).catch(function (err) {
                if (err && err.status === 409) {
                  toast('该任务已被处理', 'error');
                  load();
                } else {
                  toast(friendlyError(err), 'error');
                }
                throw err;
              });
            });
          }
        }));
        actions.appendChild(el('button', {
          class: 'btn btn-ghost',
          type: 'button',
          text: '返回列表',
          onclick: function () { navigate('/supervisor/count-tasks'); }
        }));
        container.appendChild(actions);
      }).catch(function (err) {
        renderError(container, friendlyError(err), load);
      });
    }

    load();
  }

  /* ---------------- 看板 ---------------- */

  function renderDashboard(main, title) {
    setTitle(main, title);
    var container = asyncContainer();
    main.appendChild(container);

    function load() {
      renderLoading(container);
      api('GET', '/api/dashboard/summary').then(function (data) {
        var d = (data && (data.data || data)) || {};
        clear(container);
        container.removeAttribute('aria-busy');
        var grid = el('div', { class: 'card-grid' });
        var keys = Object.keys(d).filter(function (k) {
          return typeof d[k] === 'number' || typeof d[k] === 'string';
        });
        if (!keys.length) {
          container.appendChild(el('div', { class: 'state-empty', text: '暂无数据' }));
          return;
        }
        keys.forEach(function (k) {
          grid.appendChild(el('div', { class: 'card stat-card' }, [
            el('div', { class: 'stat-label', text: k }),
            el('div', { class: 'stat-value', text: fmtNum(d[k]) })
          ]));
        });
        container.appendChild(grid);
      }).catch(function (err) {
        renderError(container, friendlyError(err), load);
      });
    }

    load();
  }

  /* ---------------- 管理员基础数据 ---------------- */

  function renderAdminCrud(main, opts) {
    setTitle(main, opts.title);
    var container = asyncContainer();
    main.appendChild(container);

    var bar = filterBar(function () { load(); }, opts.filters || []);
    main.insertBefore(bar, container);

    var createBtn = el('button', {
      class: 'btn btn-primary',
      type: 'button',
      text: opts.createLabel || '新建',
      onclick: function () { openCreateModal(); }
    });
    main.insertBefore(createBtn, container);

    function openCreateModal() {
      var fields = opts.createFields || [];
      var inputs = {};
      var body = el('div', { class: 'modal-body' });
      fields.forEach(function (f) {
        var input = el('input', {
          class: 'input',
          type: f.type || 'text',
          placeholder: f.placeholder || f.name,
          'aria-label': f.placeholder || f.name
        });
        inputs[f.name] = input;
        body.appendChild(input);
      });
      var overlay = el('div', { class: 'modal-overlay' });
      var dialog = el('div', { class: 'modal', role: 'dialog', 'aria-modal': 'true', 'aria-label': opts.createLabel || '新建' });
      dialog.appendChild(el('h2', { class: 'modal-title', text: opts.createLabel || '新建' }));
      dialog.appendChild(body);
      var errBox = el('div', { class: 'field-error', role: 'alert' });
      errBox.style.display = 'none';
      dialog.appendChild(errBox);
      var confirmBtn = el('button', { class: 'btn btn-primary', type: 'button', text: '保存' });
      var cancelBtn = el('button', { class: 'btn btn-ghost', type: 'button', text: '取消' });
      var submitting = false;
      cancelBtn.addEventListener('click', function () { if (!submitting) overlay.parentNode.removeChild(overlay); });
      confirmBtn.addEventListener('click', function () {
        if (submitting) return;
        submitting = true;
        confirmBtn.disabled = true;
        var payload = {};
        Object.keys(inputs).forEach(function (k) { payload[k] = inputs[k].value.trim(); });
        api('POST', opts.endpoint, payload).then(function () {
          overlay.parentNode.removeChild(overlay);
          toast('创建成功');
          load();
        }).catch(function (err) {
          submitting = false;
          confirmBtn.disabled = false;
          errBox.textContent = friendlyError(err);
          errBox.style.display = 'block';
        });
      });
      dialog.appendChild(el('div', { class: 'modal-actions' }, [cancelBtn, confirmBtn]));
      overlay.appendChild(dialog);
      document.body.appendChild(overlay);
    }

    function load() {
      renderLoading(container);
      api('GET', opts.endpoint + '?page=1&pageSize=50').then(function (data) {
        var items = (data && (data.items || (data.data && data.data.items))) || [];
        if (!items.length) { renderEmpty(container); return; }
        clear(container);
        container.removeAttribute('aria-busy');
        var table = el('table', { class: 'data-table' });
        var thead = el('thead', {}, el('tr', {}, opts.columns.map(function (c) {
          return el('th', { text: c.label });
        })));
        table.appendChild(thead);
        var tbody = el('tbody');
        items.forEach(function (item) {
          tbody.appendChild(el('tr', {}, opts.columns.map(function (c) {
            return el('td', { text: item[c.key] !== undefined && item[c.key] !== null ? String(item[c.key]) : '-' });
          })));
        });
        table.appendChild(tbody);
        container.appendChild(el('div', { class: 'table-wrap' }, table));
      }).catch(function (err) {
        renderError(container, friendlyError(err), load);
      });
    }

    load();
  }

  /* ---------------- 审计 / 流水 ---------------- */

  function renderAudit(main, title) {
    renderListPage(main, {
      title: title,
      endpoint: '/api/audit-logs',
      filters: [{ name: 'action', placeholder: '操作类型' }],
      render: function (items) {
        var table = el('table', { class: 'data-table' });
        table.appendChild(el('thead', {}, el('tr', {}, [
          el('th', { text: '时间' }),
          el('th', { text: '操作' }),
          el('th', { text: '对象' }),
          el('th', { text: '操作人' })
        ])));
        var tbody = el('tbody');
        items.forEach(function (a) {
          tbody.appendChild(el('tr', {}, [
            el('td', { text: fmtTime(a.createdAt || a.time) }),
            el('td', { text: a.action || '-' }),
            el('td', { text: a.target || a.refNo || '-' }),
            el('td', { text: a.operator || a.username || '-' })
          ]));
        });
        table.appendChild(tbody);
        return el('div', { class: 'table-wrap' }, table);
      }
    });
  }

  function renderStockLedger(main) {
    renderListPage(main, {
      title: '库存流水',
      endpoint: '/api/stock-ledger',
      filters: [{ name: 'sku', placeholder: 'SKU' }],
      render: function (items) {
        var table = el('table', { class: 'data-table' });
        table.appendChild(el('thead', {}, el('tr', {}, [
          el('th', { text: '时间' }),
          el('th', { text: 'SKU' }),
          el('th', { text: '类型' }),
          el('th', { class: 'num', text: '数量' }),
          el('th', { text: '库位' })
        ])));
        var tbody = el('tbody');
        items.forEach(function (s) {
          tbody.appendChild(el('tr', {}, [
            el('td', { text: fmtTime(s.createdAt || s.time) }),
            el('td', { text: s.sku || s.skuCode || '-' }),
            el('td', { text: s.type || s.action || '-' }),
            el('td', { class: 'num', text: fmtNum(s.quantity !== undefined ? s.quantity : s.qty) }),
            el('td', { text: s.location || s.locationCode || '-' })
          ]));
        });
        table.appendChild(tbody);
        return el('div', { class: 'table-wrap' }, table);
      }
    });
  }

  /* ---------------- 出库单列表 ---------------- */

  function renderOutboundList(main) {
    renderListPage(main, {
      title: '出库单',
      endpoint: '/api/outbound-orders',
      filters: [{ name: 'status', placeholder: '状态' }],
      render: function (items) {
        var table = el('table', { class: 'data-table' });
        table.appendChild(el('thead', {}, el('tr', {}, [
          el('th', { text: '订单号' }),
          el('th', { text: '状态' }),
          el('th', { class: 'num', text: '数量' }),
          el('th', { class: 'num', text: '已分配' }),
          el('th', { text: '操作' })
        ])));
        var tbody = el('tbody');
        items.forEach(function (o) {
          var qty = Number(o.quantity || 0);
          var allocated = Number(o.allocatedQuantity !== undefined ? o.allocatedQuantity : (o.allocated_quantity || 0));
          tbody.appendChild(el('tr', {}, [
            el('td', { text: o.orderNo || o.order_no || o.id || '-' }),
            el('td', { text: o.status || '-' }),
            el('td', { class: 'num', text: fmtNum(qty) }),
            el('td', { class: 'num', text: fmtNum(allocated) }),
            el('td', {}, el('button', {
              class: 'btn btn-primary btn-sm',
              type: 'button',
              text: '查看',
              onclick: function () { navigate('/owner/outbound-orders/' + encodeURIComponent(o.id)); }
            }))
          ]));
        });
        table.appendChild(tbody);
        return el('div', { class: 'table-wrap' }, table);
      }
    });
  }

  /* ---------------- 入库计划 ---------------- */

  function renderInboundList(main) {
    renderListPage(main, {
      title: '入库计划',
      endpoint: '/api/inbound-orders',
      filters: [{ name: 'status', placeholder: '状态' }],
      render: function (items) {
        var table = el('table', { class: 'data-table' });
        table.appendChild(el('thead', {}, el('tr', {}, [
          el('th', { text: '订单号' }),
          el('th', { text: '状态' }),
          el('th', { class: 'num', text: '数量' }),
          el('th', { text: '创建时间' })
        ])));
        var tbody = el('tbody');
        items.forEach(function (o) {
          tbody.appendChild(el('tr', {}, [
            el('td', { text: o.orderNo || o.order_no || o.id || '-' }),
            el('td', { text: o.status || '-' }),
            el('td', { class: 'num', text: fmtNum(o.quantity) }),
            el('td', { text: fmtTime(o.createdAt || o.created_at) })
          ]));
        });
        table.appendChild(tbody);
        return el('div', { class: 'table-wrap' }, table);
      }
    });
  }

  /* ---------------- 批次列表页 ---------------- */

  function renderBatchesPage(main, title, endpoint, extraFilter) {
    renderListPage(main, {
      title: title,
      endpoint: endpoint,
      filters: extraFilter ? [{ name: 'expired', placeholder: '是否过期' }] : [],
      render: function (items) {
        return renderBatchTable(items);
      }
    });
  }

  /* ---------------- 主渲染 ---------------- */

  function render() {
    var pathname = location.pathname;
    var route = parseRoute(pathname);
    state.route = route;

    if (route.name === 'login') {
      if (state.token && state.role) {
        var home = ROLE_HOME[state.role];
        if (home) { navigate(home, true); return; }
      }
      renderLogin();
      return;
    }

    if (!state.token || !state.role) {
      navigate('/login', true);
      return;
    }

    var requiredRole = routeRole(route);
    if (requiredRole && requiredRole !== state.role) {
      var home2 = ROLE_HOME[state.role] || '/login';
      navigate(home2, true);
      return;
    }

    var main = buildShell(route);

    switch (route.name) {
      case 'admin-dashboard':
        renderDashboard(main, '汇总');
        break;
      case 'admin-warehouses':
        renderAdminCrud(main, {
          title: '仓库',
          endpoint: '/api/warehouses',
          createLabel: '新建仓库',
          filters: [{ name: 'keyword', placeholder: '仓库名称' }],
          columns: [
            { key: 'code', label: '编码' },
            { key: 'name', label: '名称' },
            { key: 'location', label: '位置' }
          ],
          createFields: [
            { name: 'code', placeholder: '编码' },
            { name: 'name', placeholder: '名称' },
            { name: 'location', placeholder: '位置' }
          ]
        });
        break;
      case 'admin-owners':
        renderAdminCrud(main, {
          title: '货主',
          endpoint: '/api/owners',
          createLabel: '新建货主',
          filters: [{ name: 'keyword', placeholder: '货主名称' }],
          columns: [
            { key: 'code', label: '编码' },
            { key: 'name', label: '名称' },
            { key: 'contact', label: '联系人' }
          ],
          createFields: [
            { name: 'code', placeholder: '编码' },
            { name: 'name', placeholder: '名称' },
            { name: 'contact', placeholder: '联系人' }
          ]
        });
        break;
      case 'admin-skus':
        renderAdminCrud(main, {
          title: 'SKU',
          endpoint: '/api/skus',
          createLabel: '新建 SKU',
          filters: [{ name: 'keyword', placeholder: 'SKU 编码' }],
          columns: [
            { key: 'skuCode', label: 'SKU 编码' },
            { key: 'name', label: '名称' },
            { key: 'unit', label: '单位' }
          ],
          createFields: [
            { name: 'skuCode', placeholder: 'SKU 编码' },
            { name: 'name', placeholder: '名称' },
            { name: 'unit', placeholder: '单位' }
          ]
        });
        break;
      case 'admin-accounts':
        renderAdminCrud(main, {
          title: '账号',
          endpoint: '/api/accounts',
          createLabel: '新建账号',
          filters: [{ name: 'keyword', placeholder: '用户名' }],
          columns: [
            { key: 'username', label: '用户名' },
            { key: 'role', label: '角色' },
            { key: 'status', label: '状态' }
          ],
          createFields: [
            { name: 'username', placeholder: '用户名' },
            { name: 'password', type: 'password', placeholder: '密码' },
            { name: 'role', placeholder: '角色' }
          ]
        });
        break;
      case 'admin-audit':
        renderAudit(main, '审计');
        break;
      case 'supervisor-dashboard':
        renderDashboard(main, '本仓看板');
        break;
      case 'supervisor-inventory':
        renderBatchesPage(main, '库存批次', '/api/batches', false);
        break;
      case 'supervisor-count-tasks':
        renderCountTasks(main);
        break;
      case 'supervisor-count-task-detail':
        renderCountTaskDetail(main, route.id);
        break;
      case 'supervisor-expired-batches':
        renderBatchesPage(main, '过期批次', '/api/batches', true);
        break;
      case 'supervisor-audit':
        renderAudit(main, '审计');
        break;
      case 'supervisor-statistics':
        renderDashboard(main, '统计');
        break;
      case 'operator-tasks':
        renderOperatorTasks(main);
        break;
      case 'owner-dashboard':
        renderDashboard(main, '我的库存');
        break;
      case 'owner-inventory':
        renderBatchesPage(main, '我的库存', '/api/batches', false);
        break;
      case 'owner-batches':
        renderBatchesPage(main, '我的批次', '/api/batches', false);
        break;
      case 'owner-inbound-orders':
        renderInboundList(main);
        break;
      case 'owner-outbound-orders':
        renderOutboundList(main);
        break;
      case 'owner-outbound-order-detail':
        renderOutboundDetail(main, route.id);
        break;
      case 'owner-stock-ledger':
        renderStockLedger(main);
        break;
      default:
        setTitle(main, '页面不存在');
        main.appendChild(el('div', { class: 'state-empty', text: '未找到或无权访问' }));
        break;
    }
  }

  /* ---------------- 启动 ---------------- */

  function boot() {
    loadSession();
    window.addEventListener('popstate', function () { render(); });
    document.addEventListener('click', function (ev) {
      var a = ev.target && ev.target.closest ? ev.target.closest('a[data-link]') : null;
      if (a) {
        ev.preventDefault();
        navigate(a.getAttribute('href'));
      }
    });
    render();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }

  window.__m9View = {
    navigate: navigate,
    render: render,
    api: api,
    toast: toast
  };
})();