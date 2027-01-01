/* M8 role isolated browser workbench: vanilla JS + SVG, no build chain.
 * Talks to the JSON API only; all list scopes are narrowed client-side as well
 * (defence in depth) on top of the server-side role filtering.
 */
(function (global) {
  "use strict";

  var SVG_NS = "http://www.w3.org/2000/svg";

  var ICONS = {
    ticket: "M4 5h16M4 10h16M4 15h10M4 20h7",
    plus: "M12 5v14M5 12h14",
    queue: "M4 6h16M4 12h16M4 18h10",
    mine: "M12 4a4 4 0 1 0 0 8 4 4 0 0 0 0-8zM5 20c1.5-4 4-6 7-6s5.5 2 7 6",
    chart: "M4 20V9M10 20V4M16 20v-7M22 20H2",
    audit: "M6 3h9l4 4v14H6zM9 12h7M9 16h7M9 8h4",
    tenant: "M4 20V8l8-4 8 4v12M9 20v-6h6v6",
    users: "M8 11a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM2 20c1-3.5 3-5 6-5s5 1.5 6 5M17 11a3 3 0 1 0 0-6M16 20c.4-2 1.6-3.4 3.4-3.9",
    policy: "M12 3l7 3v6c0 4-3 7-7 9-4-2-7-5-7-9V6zM9 12l2 2 4-4",
    settings: "M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6zM12 2v3M12 19v3M2 12h3M19 12h3M5 5l2 2M17 17l2 2M19 5l-2 2M7 17l-2 2"
  };

  function svgIcon(name, extraClass) {
    var svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("class", "icon" + (extraClass ? " " + extraClass : ""));
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("aria-hidden", "true");
    var path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("d", ICONS[name] || ICONS.ticket);
    svg.appendChild(path);
    return svg;
  }

  var STATUS_LABELS = {
    new: "新建",
    open: "处理中",
    pending: "挂起",
    resolved: "已解决",
    closed: "已关闭"
  };

  var FIELD_LABELS = {
    id: "工单号",
    title: "标题",
    status: "状态",
    priority: "优先级",
    assignee_id: "负责人",
    created_by: "提交人",
    first_response_due_at: "首次响应期限",
    resolution_due_at: "解决期限",
    version: "版本",
    name: "名称",
    ticket_count: "工单数",
    username: "用户名",
    role: "角色",
    action: "动作",
    actor_id: "操作人",
    ticket_id: "工单",
    created_at: "时间"
  };

  var EMPLOYEE_ROLE = {
    role: "employee",
    route: "/app/employee",
    title: "甲方员工工作台",
    subtitle: "提交与跟踪我自己的工单",
    nav: [{ key: "my_tickets", label: "我的工单", icon: "ticket", href: "#my-tickets" }],
    sections: ["my_tickets", "new_ticket"]
  };

  var AGENT_ROLE = {
    role: "agent",
    route: "/app/agent",
    title: "租户坐席工作台",
    subtitle: "处理待处理队列与我负责的工单",
    nav: [
      { key: "pending_queue", label: "待处理队列", icon: "queue", href: "#pending-queue" },
      { key: "my_assigned", label: "我负责的工单", icon: "mine", href: "#my-assigned" }
    ],
    sections: ["pending_queue", "my_assigned"]
  };

  var TENANT_ADMIN_ROLE = {
    role: "tenant_admin",
    route: "/app/tenant-admin",
    title: "租户管理员工作台",
    subtitle: "管理本租户工单、成员、SLA 策略与统计审计",
    nav: [
      { key: "tenant_tickets", label: "本租户工单", icon: "ticket", href: "#tenant-tickets" },
      { key: "members", label: "成员", icon: "users", href: "#members" },
      { key: "sla_policies", label: "SLA 策略", icon: "policy", href: "#sla-policies" },
      { key: "stats", label: "统计", icon: "chart", href: "#stats" },
      { key: "audit", label: "审计", icon: "audit", href: "#audit" }
    ],
    sections: ["tenant_tickets", "members", "sla_policies", "stats", "audit"]
  };

  var PLATFORM_ADMIN_ROLE = {
    role: "platform_admin",
    route: "/app/platform-admin",
    title: "平台管理员工作台",
    subtitle: "管理租户、平台账号与全局配置",
    nav: [
      { key: "tenants", label: "租户管理", icon: "tenant", href: "#tenants" },
      { key: "platform_users", label: "平台账号", icon: "users", href: "#platform-users" },
      { key: "global_config", label: "全局配置", icon: "settings", href: "#global-config" }
    ],
    sections: ["tenants", "platform_users", "global_config"]
  };

  var ROLE_CONFIGS = {
    employee: EMPLOYEE_ROLE,
    agent: AGENT_ROLE,
    tenant_admin: TENANT_ADMIN_ROLE,
    platform_admin: PLATFORM_ADMIN_ROLE
  };

  /* ---------- tiny DOM helpers ---------- */

  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (key) {
        var value = attrs[key];
        if (value === null || value === undefined || value === false) return;
        if (key === "text") node.textContent = String(value);
        else if (key === "class") node.className = value;
        else if (key.indexOf("on") === 0 && typeof value === "function") {
          node.addEventListener(key.slice(2).toLowerCase(), value);
        } else node.setAttribute(key, value === true ? "" : String(value));
      });
    }
    (children || []).forEach(function (child) {
      if (child === null || child === undefined || child === false) return;
      node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
    });
    return node;
  }

  function clear(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
    return node;
  }

  function statusBadge(status) {
    return el("span", {
      class: "badge badge--" + String(status || "").toLowerCase(),
      text: STATUS_LABELS[status] || status || "-"
    });
  }

  function priorityBadge(priority) {
    return el("span", {
      class: "badge badge--" + String(priority || "").toLowerCase(),
      text: priority || "-"
    });
  }

  /* ---------- API ---------- */

  function api(method, path, body) {
    var options = { method: method, credentials: "same-origin", headers: {} };
    if (body !== undefined && body !== null) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    return fetch(path, options).then(function (res) {
      return res.text().then(function (text) {
        var data = null;
        if (text) {
          try {
            data = JSON.parse(text);
          } catch (err) {
            data = null;
          }
        }
        if (!res.ok) {
          var code = data && data.error && data.error.code;
          var message = (data && data.error && data.error.message) || code || ("HTTP " + res.status);
          var error = new Error(message);
          error.status = res.status;
          error.code = code || "UNKNOWN";
          throw error;
        }
        return data;
      });
    });
  }

  function listItems(payload) {
    if (!payload) return [];
    if (Array.isArray(payload)) return payload;
    if (Array.isArray(payload.items)) return payload.items;
    if (Array.isArray(payload.alerts)) return payload.alerts;
    if (Array.isArray(payload.entries)) return payload.entries;
    return [];
  }

  /* ---------- state ---------- */

  var state = {
    actor: null,
    config: null,
    tickets: [],
    detailCache: {},
    pending: false,
    loadingAll: false,
    truncated: false
  };

  function feedback(message, kind) {
    var box = document.getElementById("m8-feedback");
    if (!box) return;
    if (!message) {
      box.hidden = true;
      box.textContent = "";
      return;
    }
    box.hidden = false;
    box.className = "feedback feedback--" + (kind || "info");
    box.textContent = message;
  }

  function fail(err) {
    feedback(err && err.code ? err.code + "：" + (err.message || "") : (err && err.message) || "请求失败", "error");
  }

  /* ---------- table rendering ---------- */

  function renderTable(columns, rows, actionsBuilder) {
    var head = el("tr", null, columns.map(function (col) {
      return el("th", { text: FIELD_LABELS[col] || col });
    }));
    if (actionsBuilder) head.appendChild(el("th", { text: "操作" }));

    var body = el("tbody");
    rows.forEach(function (row) {
      var tr = el("tr", null, columns.map(function (col) {
        var value = row[col];
        var cell;
        if (col === "status") cell = el("td", null, [statusBadge(value)]);
        else if (col === "priority") cell = el("td", null, [priorityBadge(value)]);
        else if (col === "id" || col === "ticket_id") cell = el("td", { class: "cell-mono", text: value === null || value === undefined ? "-" : value });
        else cell = el("td", { text: value === null || value === undefined || value === "" ? "-" : String(value) });
        return cell;
      }));
      if (actionsBuilder) {
        var buttons = actionsBuilder(row) || [];
        tr.appendChild(el("td", null, [el("div", { class: "btn-row" }, buttons)]));
      }
      body.appendChild(tr);
    });

    return el("table", { class: "data-table" }, [el("thead", null, [head]), body]);
  }

  function renderTicketPanel(sectionKey, title, hint, rows, columns, actionsBuilder) {
    var panel = document.getElementById("panel-" + sectionKey);
    if (!panel) return;
    var host = panel.querySelector(".panel__body");
    clear(host);
    if (!rows.length) {
      host.appendChild(el("div", { class: "table-empty", text: "暂无数据" }));
      return;
    }
    host.appendChild(renderTable(columns, rows, actionsBuilder));
    if (state.truncated) {
      host.appendChild(el("div", {
        class: "table-empty",
        text: "已加载 " + state.tickets.length + " 张工单，列表超过分页上限，结果可能不完整。"
      }));
    }
  }

  /* ---------- ticket actions (role dependent) ---------- */

  function detailButton(ticket) {
    return el("button", {
      class: "btn",
      type: "button",
      onclick: function () { openDetail(ticket.id); }
    }, [svgIcon("ticket"), el("span", { text: "查看详情" })]);
  }

  function employeeActions(ticket) {
    return [detailButton(ticket), supplementButton(ticket)];
  }

  function supplementButton(ticket) {
    return el("button", {
      class: "btn",
      type: "button",
      onclick: function () { promptComment(ticket.id, "public"); }
    }, [el("span", { text: "追加补充说明" })]);
  }

  function agentQueueActions(ticket) {
    return [
      el("button", {
        class: "btn btn--primary",
        type: "button",
        onclick: function () { assignToMe(ticket); }
      }, [el("span", { text: "接单" })]),
      detailButton(ticket)
    ];
  }

  function agentMineActions(ticket) {
    var buttons = [detailButton(ticket)];
    buttons.push(el("button", {
      class: "btn",
      type: "button",
      onclick: function () { promptComment(ticket.id, "public"); }
    }, [el("span", { text: "评论" })]));
    buttons.push(el("button", {
      class: "btn",
      type: "button",
      onclick: function () { promptComment(ticket.id, "internal"); }
    }, [el("span", { text: "内部备注" })]));
    if (ticket.status === "open") {
      buttons.push(el("button", {
        class: "btn",
        type: "button",
        onclick: function () { transition(ticket.id, "suspend", ticketVersion(ticket)); }
      }, [el("span", { text: "挂起" })]));
    }
    if (ticket.status === "pending") {
      buttons.push(el("button", {
        class: "btn",
        type: "button",
        onclick: function () { transition(ticket.id, "resume", ticketVersion(ticket)); }
      }, [el("span", { text: "恢复" })]));
    }
    if (ticket.status === "open") {
      buttons.push(el("button", {
        class: "btn btn--primary",
        type: "button",
        onclick: function () { resolveTicket(ticket); }
      }, [el("span", { text: "解决" })]));
    }
    return buttons;
  }

  function adminTicketActions(ticket) {
    var buttons = [detailButton(ticket)];
    if (ticket.status === "new") {
      buttons.push(el("button", {
        class: "btn",
        type: "button",
        onclick: function () { assignToMe(ticket); }
      }, [el("span", { text: "指派" })]));
    }
    if (ticket.status === "resolved") {
      buttons.push(el("button", {
        class: "btn",
        type: "button",
        onclick: function () { transition(ticket.id, "close", ticketVersion(ticket)); }
      }, [el("span", { text: "关闭" })]));
    }
    if (ticket.status === "closed") {
      buttons.push(el("button", {
        class: "btn",
        type: "button",
        onclick: function () { transition(ticket.id, "reopen", ticketVersion(ticket)); }
      }, [el("span", { text: "重开" })]));
    }
    return buttons;
  }

  /* ---------- mutations ---------- */

  function ticketVersion(ticket) {
    if (ticket && typeof ticket.version === "number") return ticket.version;
    if (ticket && typeof ticket.version === "string" && ticket.version !== "" && !isNaN(Number(ticket.version))) {
      return Number(ticket.version);
    }
    return 1;
  }

  function mutationFailed(err) {
    fail(err);
    if (err && (err.code === "VERSION_CONFLICT" || err.code === "INVALID_TRANSITION")) {
      feedback((err.code === "VERSION_CONFLICT" ? "VERSION_CONFLICT：工单已被他人更新，已刷新最新版本。" : "INVALID_TRANSITION：当前状态不允许该操作，已刷新最新状态。"), "error");
      refresh();
    }
  }

  function assignToMe(ticket) {
    var assignee = state.actor ? state.actor.id : null;
    if (!assignee) return;
    feedback("正在接单…", "info");
    api("POST", "/api/tickets/" + encodeURIComponent(ticket.id) + "/assign", {
      assignee_id: assignee,
      version: ticketVersion(ticket)
    })
      .then(function () {
        feedback("工单 " + ticket.id + " 已指派。", "success");
        return refresh();
      })
      .catch(mutationFailed);
  }

  function transition(ticketId, action, version) {
    var payload = {};
    if (typeof version === "number" && !isNaN(version)) payload.version = version;
    feedback("正在处理…", "info");
    api("POST", "/api/tickets/" + encodeURIComponent(ticketId) + "/" + action, payload)
      .then(function () {
        feedback("操作成功。", "success");
        return refresh();
      })
      .catch(mutationFailed);
  }

  function resolveTicket(ticket) {
    var note = global.prompt("解决说明（必填）", "");
    if (note === null) return;
    note = String(note).trim();
    if (!note) {
      feedback("VALIDATION_ERROR：解决说明不能为空", "error");
      return;
    }
    api("POST", "/api/tickets/" + encodeURIComponent(ticket.id) + "/resolve", {
      resolution_note: note,
      version: ticketVersion(ticket)
    })
      .then(function () {
        feedback("工单已解决。", "success");
        return refresh();
      })
      .catch(mutationFailed);
  }

  function promptComment(ticketId, visibility) {
    var text = global.prompt(visibility === "internal" ? "内部备注（客户不可见）" : "补充说明", "");
    if (text === null) return;
    text = String(text).trim();
    if (!text) {
      feedback("VALIDATION_ERROR：内容不能为空", "error");
      return;
    }
    api("POST", "/api/tickets/" + encodeURIComponent(ticketId) + "/comments", {
      body: text,
      visibility: visibility
    })
      .then(function () {
        feedback("已提交。", "success");
        return refresh();
      })
      .catch(fail);
  }

  /* ---------- detail drawer ---------- */

  function openDetail(ticketId) {
    var drawer = document.getElementById("m8-detail");
    if (!drawer) return;
    clear(drawer);
    drawer.hidden = false;
    drawer.appendChild(el("div", { class: "table-empty", text: "加载中…" }));
    api("GET", "/api/tickets/" + encodeURIComponent(ticketId))
      .then(function (ticket) {
        state.detailCache[ticketId] = ticket;
        renderDetail(drawer, ticket);
      })
      .catch(function (err) {
        clear(drawer);
        drawer.appendChild(el("div", { class: "table-empty", text: "无法查看该工单（" + (err.code || err.message) + "）" }));
      });
  }

  function renderDetail(drawer, ticket) {
    clear(drawer);
    var head = el("div", { class: "panel__header" }, [
      el("h3", { class: "panel__title", text: "工单详情 " + ticket.id }),
      el("button", {
        class: "btn",
        type: "button",
        onclick: function () { drawer.hidden = true; clear(drawer); }
      }, [el("span", { text: "关闭" })])
    ]);
    var dl = el("dl");
    [
      ["标题", ticket.title],
      ["状态", STATUS_LABELS[ticket.status] || ticket.status],
      ["优先级", ticket.priority],
      ["负责人", ticket.assignee_id || "-"],
      ["首次响应期限", ticket.first_response_due_at || "-"],
      ["解决期限", ticket.resolution_due_at || "-"],
      ["首次响应时间", ticket.first_response_at || "-"],
      ["版本", ticket.version]
    ].forEach(function (pair) {
      dl.appendChild(el("dt", { text: pair[0] }));
      dl.appendChild(el("dd", { text: pair[1] === null || pair[1] === undefined ? "-" : String(pair[1]) }));
    });
    drawer.appendChild(head);
    drawer.appendChild(el("div", { class: "detail-drawer__body" }, [dl]));

    var comments = Array.isArray(ticket.comments) ? ticket.comments : [];
    if (state.actor && state.actor.role === "employee") {
      comments = comments.filter(function (comment) {
        return (comment.visibility || "public") === "public";
      });
    }
    var list = el("ul", { class: "comment-list" });
    comments.forEach(function (comment) {
      list.appendChild(el("li", { class: "comment-item" }, [
        el("div", {
          class: "comment-item__meta",
          text: (comment.author_role || "user") + " · " + (comment.visibility || "public") + " · " + (comment.created_at || "")
        }),
        el("div", { text: comment.body || "" })
      ]));
    });
    if (comments.length) drawer.appendChild(list);
  }

  /* ---------- per-role section renderers ---------- */

  var EMPLOYEE_COLUMNS = ["id", "title", "status", "priority", "first_response_due_at", "resolution_due_at"];
  var AGENT_COLUMNS = ["id", "title", "status", "priority", "assignee_id", "first_response_due_at", "resolution_due_at"];
  var ADMIN_COLUMNS = ["id", "title", "status", "priority", "created_by", "assignee_id", "first_response_due_at", "resolution_due_at"];

  function renderEmployee() {
    var mine = state.tickets.filter(function (t) {
      return t.tenant_id === state.actor.tenant_id && t.created_by === state.actor.id;
    });
    renderTicketPanel("my_tickets", "我的工单", "", mine, EMPLOYEE_COLUMNS, employeeActions);
    bindNewTicketForm();
  }

  function bindNewTicketForm() {
    var form = document.getElementById("m8-new-ticket-form");
    if (!form || form.dataset.bound === "1") return;
    form.dataset.bound = "1";
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      var title = form.querySelector("[name=title]").value.trim();
      var description = form.querySelector("[name=description]").value.trim();
      var priority = form.querySelector("[name=priority]").value;
      if (!title || !description) {
        feedback("VALIDATION_ERROR：标题与描述必填", "error");
        return;
      }
      api("POST", "/api/tickets", { title: title, description: description, priority: priority })
        .then(function () {
          form.reset();
          feedback("新建工单成功。", "success");
          return refresh();
        })
        .catch(fail);
    });
  }

  function renderAgent() {
    var pendingQueue = state.tickets.filter(function (t) {
      return t.tenant_id === state.actor.tenant_id && t.status === "new" && !t.assignee_id;
    });
    var mine = state.tickets.filter(function (t) {
      return t.tenant_id === state.actor.tenant_id && t.assignee_id === state.actor.id;
    });
    renderTicketPanel("pending_queue", "待处理队列", "", pendingQueue, AGENT_COLUMNS, agentQueueActions);
    renderTicketPanel("my_assigned", "我负责的工单", "", mine, AGENT_COLUMNS, agentMineActions);
  }

  function renderTenantAdmin() {
    var tickets = state.tickets.filter(function (t) {
      return t.tenant_id === state.actor.tenant_id;
    });
    renderTicketPanel("tenant_tickets", "本租户工单", "", tickets, ADMIN_COLUMNS, adminTicketActions);
  }

  /* ---------- panels rendered from JSON API ---------- */

  function fillList(sectionKey, columns, loader, actionsBuilder) {
    var panel = document.getElementById("panel-" + sectionKey);
    if (!panel) return Promise.resolve();
    var host = panel.querySelector(".panel__body");
    return loader()
      .then(function (payload) {
        var rows = listItems(payload);
        clear(host);
        if (!rows.length) {
          host.appendChild(el("div", { class: "table-empty", text: "暂无数据" }));
          return;
        }
        host.appendChild(renderTable(columns, rows, actionsBuilder));
      })
      .catch(function (err) {
        clear(host);
        host.appendChild(el("div", { class: "table-empty", text: "加载失败（" + (err.code || err.message) + "）" }));
      });
  }

  function renderStatsPanel() {
    var panel = document.getElementById("panel-stats");
    if (!panel) return Promise.resolve();
    var host = panel.querySelector(".panel__body");
    return api("GET", "/api/stats/overview")
      .then(function (data) {
        clear(host);
        var grid = el("div", { class: "stat-grid" });
        var byStatus = (data && data.by_status) || {};
        grid.appendChild(statCard("总数", data && data.total));
        ["new", "open", "pending", "resolved", "closed"].forEach(function (key) {
          grid.appendChild(statCard(STATUS_LABELS[key], byStatus[key] || 0));
        });
        grid.appendChild(statCard("SLA 超时", data && data.sla_overdue));
        host.appendChild(grid);
      })
      .catch(function (err) {
        clear(host);
        host.appendChild(el("div", { class: "table-empty", text: "统计加载失败（" + (err.code || err.message) + "）" }));
      });
  }

  function statCard(label, value) {
    return el("div", { class: "stat-card" }, [
      el("div", { class: "stat-card__value", text: value === null || value === undefined ? "0" : String(value) }),
      el("div", { class: "stat-card__label", text: label })
    ]);
  }

  function bindTenantAdminExtras() {
    fillList("sla_policies", ["priority", "first_response_minutes", "resolution_minutes"], function () {
      return api("GET", "/api/sla-policies");
    });
    renderStatsPanel();
    fillList("audit", ["action", "actor_id", "ticket_id", "created_at"], function () {
      return api("GET", "/api/audit-logs");
    });
    fillList("members", ["username", "role"], function () {
      return api("GET", "/api/tenants/" + encodeURIComponent(state.actor.tenant_id) + "/users");
    });
  }

  function bindPlatformAdminExtras() {
    fillList("tenants", ["id", "name", "ticket_count"], function () {
      return api("GET", "/api/tenants");
    });
    fillList("platform_users", ["username", "role"], function () {
      return api("GET", "/api/platform/users");
    });
    var configHost = document.querySelector("#panel-global_config .panel__body");
    if (configHost) {
      clear(configHost);
      configHost.appendChild(el("div", { class: "table-empty", text: "全局配置由平台管理员维护，不展示租户工单内容。" }));
    }
    var tenantForm = document.getElementById("m8-tenant-form");
    if (tenantForm && tenantForm.dataset.bound !== "1") {
      tenantForm.dataset.bound = "1";
      tenantForm.addEventListener("submit", function (event) {
        event.preventDefault();
        var name = tenantForm.querySelector("[name=name]").value.trim();
        if (!name) return;
        api("POST", "/api/tenants", { name: name })
          .then(function () {
            tenantForm.reset();
            feedback("租户已创建。", "success");
            return refresh();
          })
          .catch(fail);
      });
    }
    var userForm = document.getElementById("m8-platform-user-form");
    if (userForm && userForm.dataset.bound !== "1") {
      userForm.dataset.bound = "1";
      userForm.addEventListener("submit", function (event) {
        event.preventDefault();
        var username = userForm.querySelector("[name=username]").value.trim();
        var password = userForm.querySelector("[name=password]").value;
        var role = userForm.querySelector("[name=role]").value;
        if (!username || !password) {
          feedback("VALIDATION_ERROR：用户名与密码必填", "error");
          return;
        }
        api("POST", "/api/platform/users", { username: username, password: password, role: role })
          .then(function () {
            userForm.reset();
            feedback("平台账号已创建。", "success");
            return refresh();
          })
          .catch(fail);
      });
    }
  }

  /* ---------- shell ---------- */

  function buildNav(config) {
    var list = document.getElementById("m8-nav-list");
    if (!list) return;
    clear(list);
    config.nav.forEach(function (item, index) {
      var link = el("a", { href: item.href, class: index === 0 ? "is-active" : "" }, [
        svgIcon(item.icon),
        el("span", { text: item.label })
      ]);
      if (index === 0) link.setAttribute("aria-current", "page");
      link.addEventListener("click", function () {
        Array.prototype.forEach.call(list.querySelectorAll("a"), function (a) {
          a.classList.remove("is-active");
          a.removeAttribute("aria-current");
        });
        link.classList.add("is-active");
        link.setAttribute("aria-current", "page");
      });
      list.appendChild(el("li", { class: "role-nav__item" }, [link]));
    });
  }

  function renderRoleDenied(container, message) {
    clear(container);
    container.appendChild(el("div", { class: "role-denied" }, [
      el("h1", { text: "当前角色无法访问该工作台" }),
      el("p", { text: message || "页面按角色隔离，请从你有权限的入口进入。" })
    ]));
  }

  var TICKET_PAGE_SIZE = 100;
  var TICKET_MAX_PAGES = 200;

  function fetchTicketPage(page) {
    return api("GET", "/api/tickets?page=" + page + "&page_size=" + TICKET_PAGE_SIZE);
  }

  /* Walks every page reported by meta.total so role scoped lists are never
   * silently truncated by a single page request; falls back to one page when
   * the response carries no pagination meta.
   */
  function loadTickets() {
    state.loadingAll = true;
    return fetchTicketPage(1)
      .then(function (first) {
        var items = listItems(first).slice();
        var total = first && first.meta && typeof first.meta.total === "number" ? first.meta.total : items.length;
        var pages = Math.min(Math.ceil(total / TICKET_PAGE_SIZE), TICKET_MAX_PAGES);
        var chain = Promise.resolve();
        for (var page = 2; page <= pages; page += 1) {
          chain = chain.then(function (pageNo) {
            return function () {
              return fetchTicketPage(pageNo).then(function (payload) {
                var extra = listItems(payload);
                items = items.concat(extra);
                return extra.length;
              });
            };
          }(page));
        }
        return chain.then(function () {
          state.loadingAll = false;
          state.tickets = items;
          state.truncated = items.length < total;
          return state.tickets;
        });
      })
      .catch(function (err) {
        state.loadingAll = false;
        state.tickets = [];
        state.truncated = false;
        throw err;
      });
  }

  function renderSections() {
    var role = state.config.role;
    if (role === "employee") {
      renderEmployee();
    } else if (role === "agent") {
      renderAgent();
    } else if (role === "tenant_admin") {
      renderTenantAdmin();
      bindTenantAdminExtras();
    } else if (role === "platform_admin") {
      bindPlatformAdminExtras();
    }
  }

  function refresh() {
    if (!state.config) return Promise.resolve();
    if (state.config.role === "platform_admin") {
      renderSections();
      return Promise.resolve();
    }
    return loadTickets()
      .then(function () { renderSections(); })
      .catch(function (err) {
        fail(err);
        renderSections();
      });
  }

  function mount(options) {
    options = options || {};
    var pageRole = options.role || (document.body && document.body.getAttribute("data-role"));
    var container = options.root || document.getElementById("workbench") || document.body;
    var config = ROLE_CONFIGS[pageRole];
    if (!config) {
      renderRoleDenied(container, "未知角色页面。");
      return Promise.resolve(null);
    }
    state.config = config;
    state.tickets = [];
    return api("GET", "/api/auth/me")
      .then(function (actor) {
        state.actor = actor;
        if (actor.role !== config.role) {
          renderRoleDenied(container, "该页面仅对 " + config.role + " 角色开放。");
          return null;
        }
        var identity = document.getElementById("m8-identity");
        if (identity) {
          identity.textContent = (actor.username || actor.id) + " · " + actor.role + " · " + actor.tenant_id;
        }
        buildNav(config);
        return refresh().then(function () { return actor; });
      })
      .catch(function (err) {
        if (err.status === 401) {
          global.location.href = "/app/login";
          return null;
        }
        fail(err);
        return null;
      });
  }

  global.M8Workbench = {
    ROLE_CONFIGS: ROLE_CONFIGS,
    mount: mount,
    refresh: refresh,
    api: api,
    icons: ICONS,
    svgIcon: svgIcon
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () { mount(); });
  } else {
    mount();
  }
})(typeof window !== "undefined" ? window : this);
