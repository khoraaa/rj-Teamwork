"""四角色工作台前端 UI 与交互规范（单文件 HTML/JS/CSS）。"""
from __future__ import annotations




__all__ = ["render_workbench_html"]


def render_workbench_html() -> str:
    return _HTML


_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>仓储工作台</title>
<style>
:root{
  --primary:#0B4F6C; --success:#1F8A4C; --warn:#D97706; --danger:#C0392B;
  --neutral:#6B7280; --bg:#F5F7FA; --line:#E3E8EF; --text:#1F2937;
  --s1:4px; --s2:8px; --s3:12px; --s4:16px; --s6:24px;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0;background:var(--bg);color:var(--text);
  font-size:13px;line-height:20px;font-family:-apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
h1{font-size:20px;line-height:28px;margin:0 0 var(--s4);font-weight:600}
h2{font-size:16px;line-height:24px;margin:0 0 var(--s3);font-weight:600}
button{font:inherit;cursor:pointer;border-radius:4px;border:1px solid var(--line);
  background:#fff;color:var(--text);padding:6px 12px}
button.primary{background:var(--primary);border-color:var(--primary);color:#fff}
button.danger{background:var(--danger);border-color:var(--danger);color:#fff}
button:disabled{opacity:.5;cursor:not-allowed}
input,select{font:inherit;padding:6px 8px;border:1px solid var(--line);border-radius:4px;background:#fff}
a{color:var(--primary);text-decoration:none}
header.top{display:flex;align-items:center;gap:var(--s4);padding:var(--s3) var(--s4);
  background:#fff;border-bottom:1px solid var(--line);position:sticky;top:0;z-index:20}
header.top .brand{font-weight:700;color:var(--primary);font-size:15px}
header.top .spacer{flex:1}
header.top .who{color:var(--neutral);font-size:12px}
nav.mainnav{display:flex;gap:var(--s2);padding:var(--s2) var(--s4);background:#fff;
  border-bottom:1px solid var(--line);flex-wrap:wrap}
nav.mainnav a{padding:6px 10px;border-radius:4px;color:var(--text)}
nav.mainnav a.active{background:var(--primary);color:#fff}
main{padding:var(--s4);min-width:0;max-width:100%}
.card{background:#fff;border:1px solid var(--line);border-radius:6px;padding:var(--s4);
  margin-bottom:var(--s4);min-width:0}
.kpi{display:flex;gap:var(--s4);flex-wrap:wrap}
.kpi .box{flex:1 1 160px;background:#fff;border:1px solid var(--line);border-radius:6px;padding:var(--s4)}
.kpi .num{font-size:28px;line-height:32px;font-weight:700;color:var(--primary)}
.kpi .lbl{font-size:12px;line-height:18px;color:var(--neutral)}
.tablewrap{overflow:auto;max-width:100%;border:1px solid var(--line);border-radius:6px;background:#fff}
table{border-collapse:collapse;width:100%;table-layout:fixed}
th,td{padding:0 8px;height:42px;border-bottom:1px solid var(--line);text-align:left;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
thead th{position:sticky;top:0;background:#F9FAFB;z-index:2;font-weight:600;color:var(--neutral)}
td.num,th.num{text-align:right}
.tag{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;line-height:18px}
.tag.ok{background:rgba(31,138,76,.12);color:var(--success)}
.tag.warn{background:rgba(217,119,6,.12);color:var(--warn)}
.tag.err{background:rgba(192,57,43,.12);color:var(--danger)}
.tag.mut{background:rgba(107,114,128,.12);color:var(--neutral)}
.filterbar{display:flex;gap:var(--s2);align-items:center;flex-wrap:wrap;margin-bottom:var(--s3)}
.filterbar .title{font-weight:600}
.queues{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:var(--s3)}
.queue{background:#fff;border:1px solid var(--line);border-radius:6px;padding:var(--s3);min-width:0}
.queue h3{margin:0 0 var(--s2);font-size:13px;line-height:20px;display:flex;justify-content:space-between}
.queue .count{color:var(--primary);font-weight:700}
.task{border:1px solid var(--line);border-radius:4px;padding:var(--s2);margin-bottom:var(--s2);font-size:12px;line-height:18px}
.task .row{display:flex;justify-content:space-between;gap:var(--s2)}
.task .meta{color:var(--neutral)}
.toast{position:fixed;right:16px;bottom:16px;background:var(--success);color:#fff;
  padding:10px 16px;border-radius:6px;z-index:100;box-shadow:0 4px 12px rgba(0,0,0,.15)}
.modal-mask{position:fixed;inset:0;background:rgba(17,24,39,.45);display:flex;
  align-items:center;justify-content:center;z-index:90}
.modal{background:#fff;border-radius:8px;padding:var(--s4);width:420px;max-width:92vw}
.modal h3{margin:0 0 var(--s3);font-size:16px;line-height:24px}
.modal .body{font-size:13px;line-height:20px;margin-bottom:var(--s3)}
.modal{max-height:90vh;overflow:auto}
.modal .field{margin-bottom:var(--s2)}
.modal .field label{display:block;font-size:12px;color:var(--neutral);margin-bottom:3px}
.modal .field input,.modal .field select{width:100%}
.modal .actions{display:flex;justify-content:flex-end;gap:var(--s2)}
.err{color:var(--danger)}
.state{padding:var(--s4);text-align:center;color:var(--neutral)}
.skel{height:42px;background:linear-gradient(90deg,#eef1f5,#f7f9fb,#eef1f5);margin-bottom:6px;border-radius:4px}
.login-wrap{max-width:360px;margin:80px auto;background:#fff;border:1px solid var(--line);
  border-radius:8px;padding:var(--s6)}
.login-wrap .field{margin-bottom:var(--s3)}
.login-wrap label{display:block;font-size:12px;color:var(--neutral);margin-bottom:4px}
.login-wrap input{width:100%}
.diff-pos{color:#1F8A4C}
.diff-neg{color:#C0392B}
</style>
</head>
<body>
<div id="app"><main><h1>仓储工作台</h1><form class="filterbar" aria-label="筛选"><span class="title">筛选</span><input type="search" aria-label="关键字" placeholder="输入关键字"><button type="button" class="primary">加载工作台</button></form><p>正在加载四角色工作台，请稍候…</p></main></div>
<script>
(function(){
"use strict";
var TOKEN_KEY="wb_token";
var USER_KEY="wb_user";
var appEl=document.getElementById("app");

function getToken(){try{return localStorage.getItem(TOKEN_KEY)||"";}catch(e){return "";}}
function setToken(t){try{localStorage.setItem(TOKEN_KEY,t||"");}catch(e){}}
function clearAuth(){try{localStorage.removeItem(TOKEN_KEY);localStorage.removeItem(USER_KEY);}catch(e){}}
function getUser(){try{return JSON.parse(localStorage.getItem(USER_KEY)||"null");}catch(e){return null;}}
function setUser(u){try{localStorage.setItem(USER_KEY,JSON.stringify(u||null));}catch(e){}}

function normRole(r){
  r=String(r||"").toLowerCase();
  if(r==="admin")return "admin";
  if(r==="supervisor"||r==="manager")return "supervisor";
  if(r==="operator"||r==="clerk"||r==="keeper"||r==="warehouse_operator"||r==="warehouse_keeper")return "operator";
  if(r==="owner")return "owner";
  return r;
}
var HOME={admin:"/admin/dashboard",supervisor:"/supervisor/dashboard",operator:"/operator/tasks",owner:"/owner/dashboard"};
var NAV={
  admin:[["汇总","/admin/dashboard"],["仓库","/admin/warehouses"],["货主","/admin/owners"],["SKU","/admin/skus"],["账号","/admin/accounts"],["审计","/admin/audit"]],
  supervisor:[["本仓看板","/supervisor/dashboard"],["库存批次","/supervisor/inventory"],["盘点任务","/supervisor/count-tasks"],["过期批次","/supervisor/expired-batches"],["审计","/supervisor/audit"],["统计","/supervisor/statistics"]],
  operator:[],
  owner:[["我的库存","/owner/inventory"],["我的批次","/owner/batches"],["入库计划","/owner/inbound-orders"],["出库单","/owner/outbound-orders"],["库存流水","/owner/stock-ledger"]]
};

function esc(s){return String(s==null?"":s).replace(/[&<>"']/g,function(c){
  return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c];});}

function toast(msg){
  var d=document.createElement("div");
  d.className="toast";d.textContent=msg;d.setAttribute("role","status");
  document.body.appendChild(d);
  setTimeout(function(){if(d.parentNode)d.parentNode.removeChild(d);},2600);
}

function api(method,path,body){
  var headers={"Accept":"application/json"};
  var t=getToken();
  if(t)headers["Authorization"]="Bearer "+t;
  var opt={method:method,headers:headers};
  if(body!==undefined&&body!==null){headers["Content-Type"]="application/json";opt.body=JSON.stringify(body);}
  return fetch(path,opt).then(function(res){
    return res.text().then(function(txt){
      var data=null;
      try{data=txt?JSON.parse(txt):null;}catch(e){data=null;}
      if(res.status===401){
        clearAuth();
        if(location.pathname!=="/login"){history.replaceState({},"","/login");render();}
        return Promise.reject({status:401,code:"UNAUTHORIZED",message:"登录已过期，请重新登录"});
      }
      if(!res.ok){
        var code=(data&&data.code)||("HTTP_"+res.status);
        var msg=(data&&data.message)||"请求失败";
        if(res.status===403)msg="权限不足";
        if(res.status===404)msg="未找到或无权访问";
        return Promise.reject({status:res.status,code:code,message:msg,data:data});
      }
      return data==null?{}:data;
    });
  },function(){
    return Promise.reject({status:0,code:"NETWORK",message:"网络异常"});
  });
}

function navigate(path){
  if(location.pathname!==path)history.pushState({},"",path);
  render();
}
window.addEventListener("popstate",render);

function modal(opts){
  return new Promise(function(resolve){
    var mask=document.createElement("div");
    mask.className="modal-mask";
    var lines=(opts.bodyLines||[]).map(function(l){return "<div>"+esc(l)+"</div>";}).join("");
    var reasonHtml=opts.requiresReason?
      '<div class="field"><input id="md-reason" placeholder="请输入理由" style="width:100%"></div><div id="md-reason-err" class="err"></div>':"";
    mask.innerHTML='<div class="modal" role="dialog" aria-modal="true">'+
      '<h3>'+esc(opts.title||"确认")+'</h3>'+
      '<div class="body">'+lines+'</div>'+reasonHtml+
      '<div class="actions">'+
      '<button type="button" id="md-cancel">'+esc(opts.cancelLabel||"取消")+'</button>'+
      '<button type="button" id="md-ok" class="'+(opts.danger?"danger":"primary")+'">'+esc(opts.confirmLabel||"确认")+'</button>'+
      '</div></div>';
    document.body.appendChild(mask);
    var okBtn=mask.querySelector("#md-ok");
    var cancelBtn=mask.querySelector("#md-cancel");
    var reasonInput=mask.querySelector("#md-reason");
    var reasonErr=mask.querySelector("#md-reason-err");
    function close(val){if(mask.parentNode)mask.parentNode.removeChild(mask);resolve(val);}
    function sync(){
      if(!opts.requiresReason)return;
      var v=(reasonInput.value||"").trim();
      if(!v){okBtn.disabled=true;if(reasonErr)reasonErr.textContent="请填写驳回理由";}
      else{okBtn.disabled=false;if(reasonErr)reasonErr.textContent="";}
    }
    if(opts.requiresReason){sync();reasonInput.addEventListener("input",sync);}
    cancelBtn.addEventListener("click",function(){close(null);});
    okBtn.addEventListener("click",function(){
      if(opts.requiresReason){
        var v=(reasonInput.value||"").trim();
        if(!v)return;
        close({reason:v});
      }else{
        close({ok:true});
      }
    });
  });
}

function setBusy(container,busy){
  if(!container)return;
  if(busy)container.setAttribute("aria-busy","true");
  else container.removeAttribute("aria-busy");
}

function formModal(opts){
  return new Promise(function(resolve){
    var mask=document.createElement("div");
    mask.className="modal-mask";
    var fields=opts.fields||[];
    mask.innerHTML='<div class="modal" role="dialog" aria-modal="true">'+
      '<h3>'+esc(opts.title||"填写")+'</h3>'+
      fields.map(function(f,i){
        var id="fm-"+i;
        var value=f.value==null?"":String(f.value);
        var control;
        if(f.type==="select"){
          control='<select id="'+id+'">'+(f.options||[]).map(function(o){
            return '<option value="'+esc(o.value)+'"'+(String(o.value)===value?" selected":"")+'>'+esc(o.label)+'</option>';
          }).join("")+'</select>';
        }else{
          control='<input id="'+id+'" type="'+esc(f.type||"text")+'" value="'+esc(value)+'"'+
            (f.placeholder?' placeholder="'+esc(f.placeholder)+'"':"")+(f.required?" required":"")+'>';
        }
        return '<div class="field"><label for="'+id+'">'+esc(f.label||f.name)+(f.required?" *":"")+'</label>'+control+'</div>';
      }).join("")+
      '<div id="fm-err" class="err"></div>'+
      '<div class="actions"><button type="button" id="fm-cancel">取消</button>'+
      '<button type="button" id="fm-ok" class="primary">保存</button></div></div>';
    document.body.appendChild(mask);
    var errEl=mask.querySelector("#fm-err");
    function close(val){if(mask.parentNode)mask.parentNode.removeChild(mask);resolve(val);}
    mask.querySelector("#fm-cancel").addEventListener("click",function(){close(null);});
    mask.querySelector("#fm-ok").addEventListener("click",function(){
      var out={};
      for(var i=0;i<fields.length;i++){
        var el=mask.querySelector("#fm-"+i);
        var f=fields[i];
        var raw=(el.value||"").trim();
        if(f.required&&raw===""){errEl.textContent=(f.label||f.name)+"不能为空";el.focus();return;}
        if(raw==="")continue;
        if(f.type==="number"){
          var n=Number(raw);
          if(!isFinite(n)){errEl.textContent=(f.label||f.name)+"必须是数字";el.focus();return;}
          out[f.name]=n;
        }else out[f.name]=raw;
      }
      close(out);
    });
  });
}

function loadingHtml(){return '<div class="state" aria-busy="true">加载中<div class="skel"></div><div class="skel"></div></div>';}
function emptyHtml(){return '<div class="state">暂无数据</div>';}
function errorHtml(msg,retryId){return '<div class="state"><div class="err">加载失败：'+esc(msg||"")+'</div><button type="button" data-retry="'+esc(retryId||"")+'">重试</button></div>';}

function headerHtml(user){
  var role=normRole(user&&user.role);
  var name=(user&&(user.username||user.name||user.account))||"";
  return '<header class="top"><span class="brand">仓储工作台</span>'+
    '<span class="spacer"></span>'+
    '<span class="who">'+esc(name)+' · '+esc(role)+'</span>'+
    '<button type="button" id="btn-logout">退出</button></header>';
}
function navHtml(role,path){
  var items=NAV[role]||[];
  if(!items.length)return "";
  return '<nav class="mainnav" aria-label="主导航">'+items.map(function(it){
    var active=(path===it[1]||path.indexOf(it[1]+"/")===0)?" active":"";
    return '<a href="'+esc(it[1])+'" class="'+active.trim()+'" data-nav="'+esc(it[1])+'">'+esc(it[0])+'</a>';
  }).join("")+'</nav>';
}

function bindNav(root){
  root.querySelectorAll("a[data-nav]").forEach(function(a){
    a.addEventListener("click",function(e){e.preventDefault();navigate(a.getAttribute("data-nav"));});
  });
  var lo=root.querySelector("#btn-logout");
  if(lo)lo.addEventListener("click",function(){clearAuth();navigate("/login");});
}

function renderLogin(){
  appEl.innerHTML='<div class="login-wrap"><h1>登录</h1>'+
    '<div class="field"><label>账号</label><input id="lg-user" autocomplete="username"></div>'+
    '<div class="field"><label>密码</label><input id="lg-pass" type="password" autocomplete="current-password"></div>'+
    '<div id="lg-err" class="err"></div>'+
    '<button type="button" id="lg-submit" class="primary" style="width:100%">登录</button></div>';
  var btn=document.getElementById("lg-submit");
  var errEl=document.getElementById("lg-err");
  function doLogin(){
    var u=(document.getElementById("lg-user").value||"").trim();
    var p=document.getElementById("lg-pass").value||"";
    errEl.textContent="";
    btn.disabled=true;
    api("POST","/api/session",{username:u,password:p}).then(function(data){
      btn.disabled=false;
      var token=data&&(data.token||(data.data&&data.data.token));
      var user=data&&(data.user||(data.data&&data.data.user));
      if(!token){errEl.textContent="登录失败";return;}
      setToken(token);setUser(user);
      var role=normRole(user&&user.role);
      var home=HOME[role]||"/login";
      history.replaceState({},"",home);
      render();
    },function(err){
      btn.disabled=false;
      errEl.textContent=(err&&err.message)||"登录失败";
    });
  }
  btn.addEventListener("click",doLogin);
  document.getElementById("lg-pass").addEventListener("keydown",function(e){if(e.key==="Enter")doLogin();});
}

function shell(role,path,title,bodyHtml){
  var user=getUser();
  appEl.innerHTML=headerHtml(user)+navHtml(role,path)+'<main><h1>'+esc(title)+'</h1>'+bodyHtml+'</main>';
  bindNav(appEl);
}

function filterBarHtml(id){
  return '<div class="filterbar" id="'+esc(id)+'"><span class="title">筛选</span>'+
    '<input placeholder="关键字" id="'+esc(id)+'-kw">'+
    '<button type="button" class="primary" id="'+esc(id)+'-go">筛选</button>'+
    '<button type="button" id="'+esc(id)+'-refresh">刷新</button></div>';
}

function fmtDate(v){return v==null?"":String(v).slice(0,10);}
function isExpired(b){
  if(b&&typeof b.expired==="boolean")return b.expired;
  if(b&&String(b.status||"").toLowerCase()==="expired")return true;
  var d=b&&(b.expiryDate||b.expiry_date);
  if(!d)return false;
  var today=new Date().toISOString().slice(0,10);
  return String(d).slice(0,10)<today;
}
function batchLabel(b){
  return (b&&(b.batchNo||b.batch_no||b.batchLabel||b.batchCode))||(b&&b.batchId)||(b&&b.id)||"";
}
function batchIdOf(b){return (b&&(b.batchId||b.id))||"";}
function num(v){var n=Number(v);return isNaN(n)?0:n;}

function batchTableHtml(items){
  var rows=items.slice().sort(function(a,b){
    var ea=String(a.expiryDate||a.expiry_date||"");
    var eb=String(b.expiryDate||b.expiry_date||"");
    if(ea<eb)return -1;if(ea>eb)return 1;
    var ia=String(batchIdOf(a)),ib=String(batchIdOf(b));
    return ia<ib?-1:ia>ib?1:0;
  });
  var head='<thead><tr>'+
    '<th>到期日</th><th>批次</th><th>库位</th>'+
    '<th class="num">数量</th><th class="num">锁定量</th><th class="num">可用量</th><th>状态</th>'+
    '</tr></thead>';
  var body=rows.map(function(b){
    var exp=isExpired(b);
    var statusTag=exp?'<span class="tag err">过期</span>':'<span class="tag ok">正常</span>';
    var qty=b.quantity!=null?b.quantity:b.qty;
    var locked=b.lockedQuantity!=null?b.lockedQuantity:(b.locked_quantity!=null?b.locked_quantity:b.locked);
    var avail=b.availableQuantity!=null?b.availableQuantity:(b.available_quantity!=null?b.available_quantity:b.available);
    return '<tr>'+
      '<td>'+esc(fmtDate(b.expiryDate||b.expiry_date))+'</td>'+
      '<td>'+esc(batchLabel(b))+'</td>'+
      '<td>'+esc(b.location||b.locationCode||b.location_code||"")+'</td>'+
      '<td class="num">'+esc(num(qty))+'</td>'+
      '<td class="num">'+esc(num(locked))+'</td>'+
      '<td class="num">'+esc(num(avail))+'</td>'+
      '<td>'+statusTag+'</td>'+
      '</tr>';
  }).join("");
  return '<div class="tablewrap"><table>'+head+'<tbody>'+body+'</tbody></table></div>';
}

function listItems(data){
  if(!data)return [];
  if(Array.isArray(data))return data;
  if(Array.isArray(data.items))return data.items;
  if(Array.isArray(data.data))return data.data;
  if(data.data&&Array.isArray(data.data.items))return data.data.items;
  return [];
}

function renderBatchesPage(role,path,title,extraQuery){
  shell(role,path,title,filterBarHtml("bt")+'<div id="bt-body">'+loadingHtml()+'</div>');
  function load(){
    var body=document.getElementById("bt-body");
    body.innerHTML=loadingHtml();
    var q=extraQuery||"";
    api("GET","/api/batches?page=1&pageSize=200"+q).then(function(data){
      var items=listItems(data);
      if(!items.length){body.innerHTML=emptyHtml();return;}
      body.innerHTML=batchTableHtml(items);
    },function(err){
      body.innerHTML=errorHtml(err&&err.message,"bt");
      var r=body.querySelector("[data-retry]");
      if(r)r.addEventListener("click",load);
    });
  }
  document.getElementById("bt-refresh").addEventListener("click",load);
  document.getElementById("bt-go").addEventListener("click",load);
  load();
}

function renderOutboundDetail(id){
  var role=normRole(getUser()&&getUser().role);
  var path=location.pathname;
  shell(role,path,"出库单详情",'<div id="od-body">'+loadingHtml()+'</div>');
  function load(){
    var body=document.getElementById("od-body");
    body.innerHTML=loadingHtml();
    api("GET","/api/outbound-orders/"+encodeURIComponent(id)).then(function(data){
      var o=(data&&data.data&&!Array.isArray(data.data))?data.data:data;
      if(!o||typeof o!=="object"){body.innerHTML=emptyHtml();return;}
      var qty=num(o.quantity);
      var allocQty=o.allocatedQuantity!=null?num(o.allocatedQuantity):num(o.allocated_quantity);
      var unalloc=qty-allocQty;
      var status=String(o.status||"");
      var allocs=o.allocations||[];
      var canRetry=(status==="partially_allocated"||status==="created")&&unalloc>0;
      var allocRows=allocs.slice().sort(function(a,b){
        var ea=String(a.expiryDate||a.expiry_date||"");
        var eb=String(b.expiryDate||b.expiry_date||"");
        if(ea<eb)return -1;if(ea>eb)return 1;
        var ia=String(a.batchId||a.id||""),ib=String(b.batchId||b.id||"");
        return ia<ib?-1:ia>ib?1:0;
      }).map(function(a){
        return '<tr><td>'+esc(fmtDate(a.expiryDate||a.expiry_date))+'</td>'+
          '<td>'+esc(a.batchNo||a.batch_no||a.batchId||a.id||"")+'</td>'+
          '<td>'+esc(a.location||a.locationCode||a.location_code||"")+'</td>'+
          '<td class="num">'+esc(num(a.quantity!=null?a.quantity:a.qty))+'</td></tr>';
      }).join("");
      var allocTable=allocs.length?
        '<div class="tablewrap"><table><thead><tr><th>到期日</th><th>批次</th><th>库位</th><th class="num">数量</th></tr></thead><tbody>'+allocRows+'</tbody></table></div>':
        '<div class="state">暂无数据</div>';
      var retryBtn=canRetry?'<button type="button" class="primary" id="od-retry">重试分配</button>':"";
      body.innerHTML='<div class="card">'+
        '<div style="margin-bottom:8px">订单号：'+esc(o.orderNo||o.order_no||o.id||id)+'</div>'+
        '<div style="margin-bottom:8px">已分配 '+esc(allocQty)+' / 未分配 '+esc(unalloc)+'</div>'+
        '<div style="margin-bottom:8px">状态：'+esc(status)+'</div>'+
        '<div style="margin-bottom:8px">'+retryBtn+'</div>'+
        '<h2>锁定批次</h2>'+allocTable+
        '</div>';
      var rb=document.getElementById("od-retry");
      if(rb)rb.addEventListener("click",function(){
        rb.disabled=true;
        api("POST","/api/outbound-orders/"+encodeURIComponent(id)+"/allocate",{}).then(function(){
          toast("分配成功");load();
        },function(err){
          rb.disabled=false;
          if(err&&err.status===409){toast((err&&err.message)||"冲突");load();}
          else toast((err&&err.message)||"分配失败");
        });
      });
    },function(err){
      body.innerHTML=errorHtml(err&&err.message,"od");
      var r=body.querySelector("[data-retry]");
      if(r)r.addEventListener("click",load);
    });
  }
  load();
}

function renderOperatorTasks(){
  var role="operator";
  var path="/operator/tasks";
  shell(role,path,"任务队列",'<div id="op-body">'+loadingHtml()+'</div>');
  function load(){
    var body=document.getElementById("op-body");
    body.innerHTML=loadingHtml();
    Promise.all([
      api("GET","/api/inbound-orders?page=1&pageSize=200").catch(function(){return {};}),
      api("GET","/api/outbound-orders?page=1&pageSize=200").catch(function(){return {};}),
      api("GET","/api/count-tasks?page=1&pageSize=200").catch(function(){return {};})
    ]).then(function(res){
      var inb=listItems(res[0]);
      var outb=listItems(res[1]);
      var counts=listItems(res[2]);
      var qReceive=inb.filter(function(o){var s=String(o.status||"");return s==="created"||s==="pending"||s==="received"||s==="putaway";});
      var qPick=outb.filter(function(o){return String(o.status||"")==="allocated";});
      var qPack=outb.filter(function(o){return String(o.status||"")==="picked";});
      var qShip=outb.filter(function(o){return String(o.status||"")==="packed";});
      var qCount=counts.filter(function(o){return String(o.status||"")==="counting";});
      function taskHtml(o,kind){
        var ref=o.orderNo||o.order_no||o.id||"";
        var sku=o.sku||o.skuId||o.sku_id||"";
        var qty=o.plannedQuantity!=null?o.plannedQuantity:(o.quantity!=null?o.quantity:o.qty);
        var loc=o.location||o.locationCode||o.location_code||"";
        var time=o.createdAt||o.created_at||o.updatedAt||o.updated_at||"";
        var btn="";
        if(kind==="receive")btn='<button type="button" class="primary" data-act="receive" data-id="'+esc(o.id||"")+'" data-qty="'+esc(qty==null?"":qty)+'">收货</button>';
        if(kind==="pick")btn='<button type="button" class="primary" data-act="pick" data-id="'+esc(o.id||"")+'">拣货</button>';
        if(kind==="pack")btn='<button type="button" class="primary" data-act="pack" data-id="'+esc(o.id||"")+'">打包</button>';
        if(kind==="ship")btn='<button type="button" class="primary" data-act="ship" data-id="'+esc(o.id||"")+'">发货</button>';
        if(kind==="count")btn='<button type="button" class="primary" data-act="count" data-id="'+esc(o.id||"")+'">录入</button>';
        return '<div class="task" data-task-id="'+esc(o.id||"")+'">'+
          '<div class="row"><span>'+esc(ref)+'</span><span class="meta">'+esc(time)+'</span></div>'+
          '<div class="meta">SKU：'+esc(sku)+'</div>'+
          '<div class="meta">数量：'+esc(num(qty))+' · 库位：'+esc(loc)+'</div>'+
          '<div style="margin-top:4px">'+btn+'</div></div>';
      }
      function queueHtml(title,items,kind){
        return '<div class="queue" data-queue="'+esc(kind)+'">'+
          '<h3><span>'+esc(title)+'</span><span class="count" data-count="'+esc(kind)+'">'+items.length+'</span></h3>'+
          (items.length?items.map(function(o){return taskHtml(o,kind);}).join(""):'<div class="state">暂无数据</div>')+
          '</div>';
      }
      body.innerHTML='<div class="queues">'+
        queueHtml("待收货/待上架",qReceive,"receive")+
        queueHtml("待拣货",qPick,"pick")+
        queueHtml("待打包",qPack,"pack")+
        queueHtml("待发货",qShip,"ship")+
        queueHtml("盘点录入",qCount,"count")+
        '</div>';
      body.querySelectorAll("button[data-act]").forEach(function(b){
        b.addEventListener("click",function(){
          var act=b.getAttribute("data-act");
          var id=b.getAttribute("data-id");
          if(act==="pick"){
            modal({title:"确认拣货",bodyLines:["确认执行拣货操作？"],confirmLabel:"确认",cancelLabel:"取消",danger:false,requiresReason:false}).then(function(r){
              if(!r)return;
              b.disabled=true;
              api("POST","/api/outbound-orders/"+encodeURIComponent(id)+"/pick",{}).then(function(){
                toast("拣货成功");load();
              },function(err){
                b.disabled=false;
                toast((err&&err.message)||"拣货失败");
                if(err&&err.status===409)load();
              });
            });
          }else if(act==="pack"){
            b.disabled=true;
            api("POST","/api/outbound-orders/"+encodeURIComponent(id)+"/pack",{}).then(function(){
              toast("打包成功");load();
            },function(err){b.disabled=false;toast((err&&err.message)||"打包失败");});
          }else if(act==="ship"){
            modal({title:"确认发货",bodyLines:["确认发货？"],confirmLabel:"确认",cancelLabel:"取消",danger:false,requiresReason:false}).then(function(r){
              if(!r)return;
              b.disabled=true;
              api("POST","/api/outbound-orders/"+encodeURIComponent(id)+"/ship",{}).then(function(){
                toast("发货成功");load();
              },function(err){b.disabled=false;toast((err&&err.message)||"发货失败");});
            });
          }else if(act==="receive"){
            b.disabled=true;
            var planned=num(b.getAttribute("data-qty"));
            formModal({title:"确认收货",fields:[
              {name:"receivedQuantity",label:"实收数量",type:"number",required:true,value:planned>0?planned:1},
              {name:"productionDate",label:"生产日期",type:"date",required:true,value:isoDate(0)},
              {name:"expiryDate",label:"到期日",type:"date",required:true,value:isoDate(180)},
              {name:"location",label:"库位",required:true,value:"A-01"}
            ]}).then(function(v){
              if(v)return api("POST","/api/inbound-orders/"+encodeURIComponent(id)+"/receive",v);
              b.disabled=false;
              return null;
            }).then(function(r){
              if(r===undefined||r===null)return;
              toast("收货成功");load();
            },function(err){
              b.disabled=false;
              toast((err&&err.message)||"收货失败");
            });
          }else if(act==="count"){
            navigate("/operator/count-tasks/"+encodeURIComponent(id));
          }
        });
      });
    },function(err){
      body.innerHTML=errorHtml(err&&err.message,"op");
      var r=body.querySelector("[data-retry]");
      if(r)r.addEventListener("click",load);
    });
  }
  load();
}

function renderCountTasks(){
  var role=normRole(getUser()&&getUser().role);
  var path="/supervisor/count-tasks";
  shell(role,path,"盘点任务",filterBarHtml("ct")+'<button type="button" class="primary" id="ct-new">新建盘点任务</button><div id="ct-body">'+loadingHtml()+'</div>');
  document.getElementById("ct-new").addEventListener("click",function(){
    var btn=document.getElementById("ct-new");
    btn.disabled=true;
    api("GET","/api/batches?page=1&pageSize=200").then(function(data){
      btn.disabled=false;
      var batches=listItems(data);
      if(!batches.length){toast("暂无库存批次可盘点");return;}
      var opts=batches.map(function(b){
        var avail=b.availableQuantity!=null?b.availableQuantity:(num(b.quantity)-num(b.reserved));
        return {value:batchIdOf(b),label:(b.batchNo||b.batchCode||b.id)+" · 可用 "+num(avail)+" · "+(b.warehouseId||"")};
      });
      formModal({title:"新建盘点任务",fields:[{name:"batchId",label:"库存批次",type:"select",required:true,options:opts}]}).then(function(v){
        if(!v)return;
        var b=batches.filter(function(x){return String(batchIdOf(x))===String(v.batchId);})[0]||{};
        api("POST","/api/count-tasks",{batchId:v.batchId,warehouseId:b.warehouseId||(getUser()&&getUser().warehouseId)||""}).then(function(){
          toast("盘点任务已创建");load();
        },function(err){toast((err&&err.message)||"创建失败");});
      });
    },function(err){btn.disabled=false;toast((err&&err.message)||"无法加载批次");});
  });
  function load(){
    var body=document.getElementById("ct-body");
    body.innerHTML=loadingHtml();
    api("GET","/api/count-tasks?page=1&pageSize=200").then(function(data){
      var items=listItems(data);
      if(!items.length){body.innerHTML=emptyHtml();return;}
      body.innerHTML=items.map(function(t){
        var status=String(t.status||"");
        var diff=t.difference!=null?t.difference:(num(t.countedQuantity)-num(t.snapshotQuantity));
        var tag=status==="review"?'<span class="tag warn">待审批</span>':'<span class="tag mut">'+esc(status)+'</span>';
        return '<div class="card" data-count-id="'+esc(t.id||"")+'">'+
          '<div style="display:flex;justify-content:space-between;align-items:center">'+
          '<span>任务：'+esc(t.id||"")+'</span>'+tag+'</div>'+
          '<div>差异：'+esc(diff)+'</div>'+
          '<div style="margin-top:8px"><button type="button" class="primary" data-open="'+esc(t.id||"")+'">查看详情</button></div>'+
          '</div>';
      }).join("");
      body.querySelectorAll("button[data-open]").forEach(function(b){
        b.addEventListener("click",function(){navigate("/supervisor/count-tasks/"+encodeURIComponent(b.getAttribute("data-open")));});
      });
    },function(err){
      body.innerHTML=errorHtml(err&&err.message,"ct");
      var r=body.querySelector("[data-retry]");
      if(r)r.addEventListener("click",load);
    });
  }
  document.getElementById("ct-refresh").addEventListener("click",load);
  document.getElementById("ct-go").addEventListener("click",load);
  load();
}

function renderCountTaskDetail(id){
  var role=normRole(getUser()&&getUser().role);
  var path=location.pathname;
  shell(role,path,"盘点任务详情",'<div id="ctd-body">'+loadingHtml()+'</div>');
  function load(){
    var body=document.getElementById("ctd-body");
    body.innerHTML=loadingHtml();
    api("GET","/api/count-tasks/"+encodeURIComponent(id)).then(function(data){
      var t=(data&&data.data&&!Array.isArray(data.data))?data.data:data;
      if(!t||typeof t!=="object"){body.innerHTML=emptyHtml();return;}
      var line=(Array.isArray(t.items)&&t.items[0])?t.items[0]:t;
      var snap=num(line.snapshotQuantity);
      var counted=num(line.countedQuantity!=null?line.countedQuantity:line.quantity);
      var diff=counted-snap;
      var diffCls=diff>0?"diff-pos":(diff<0?"diff-neg":"");
      var status=String(t.status||"");
      var reviewTag=status==="review"?'<span class="tag warn">待审批</span>':'<span class="tag mut">'+esc(status)+'</span>';
      var actions="";
      if(role==="supervisor"&&status==="review"){
        actions='<div style="margin-top:12px"><button type="button" class="primary" id="ctd-approve">审批通过</button> '+
          '<button type="button" class="danger" id="ctd-reject">驳回</button></div>';
      }else if(role==="operator"&&status==="counting"){
        actions='<div class="field" style="margin-top:12px"><label for="ctd-count">实盘数量</label>'+
          '<input id="ctd-count" type="number" min="0" value="'+esc(snap)+'"></div>'+
          '<button type="button" class="primary" id="ctd-save">提交盘点</button>';
      }
      body.innerHTML='<div class="card">'+
        '<div>快照数量：'+esc(snap)+'</div>'+
        '<div>实盘数量：'+esc(counted)+'</div>'+
        '<div>差异：<span class="'+diffCls+'">'+esc(diff)+'</span></div>'+
        '<div style="margin-top:8px">状态：'+reviewTag+'</div>'+
        actions+'</div>';
      var saveBtn=document.getElementById("ctd-save");
      if(saveBtn)saveBtn.addEventListener("click",function(){
        var countEl=document.getElementById("ctd-count");
        var raw=String(countEl.value||"").trim();
        if(raw===""||isNaN(Number(raw))){toast("请输入有效的实盘数量");return;}
        saveBtn.disabled=true;
        api("POST","/api/count-tasks/"+encodeURIComponent(id)+"/count",{countedQuantity:Number(raw)}).then(function(){
          return api("POST","/api/count-tasks/"+encodeURIComponent(id)+"/submit",{});
        }).then(function(){
          toast("盘点已提交");load();
        },function(err){saveBtn.disabled=false;toast((err&&err.message)||"提交失败");});
      });
      var approveBtn=document.getElementById("ctd-approve");
      if(approveBtn)approveBtn.addEventListener("click",function(){
        var b=document.getElementById("ctd-approve");
        b.disabled=true;
        api("POST","/api/count-tasks/"+encodeURIComponent(id)+"/approve",{}).then(function(){
          toast("审批通过");load();
        },function(err){
          b.disabled=false;
          if(err&&err.status===409){toast("该任务已被处理");load();}
          else toast((err&&err.message)||"审批失败");
        });
      });
      var rejectBtn=document.getElementById("ctd-reject");
      if(rejectBtn)rejectBtn.addEventListener("click",function(){
        modal({title:"驳回盘点",bodyLines:["请输入驳回理由"],confirmLabel:"确认驳回",cancelLabel:"取消",danger:true,requiresReason:true}).then(function(r){
          if(!r)return;
          var b=document.getElementById("ctd-reject");
          b.disabled=true;
          api("POST","/api/count-tasks/"+encodeURIComponent(id)+"/reject",{reason:r.reason}).then(function(){
            toast("已驳回");load();
          },function(err){
            b.disabled=false;
            if(err&&err.status===409){toast("该任务已被处理");load();}
            else toast((err&&err.message)||"驳回失败");
          });
        });
      });
    },function(err){
      body.innerHTML=errorHtml(err&&err.message,"ctd");
      var r=body.querySelector("[data-retry]");
      if(r)r.addEventListener("click",load);
    });
  }
  load();
}

function renderDashboard(role,path,title){
  shell(role,path,title,'<div id="db-body">'+loadingHtml()+'</div>');
  var labels={warehouseCount:"仓库",ownerCount:"货主",skuCount:"SKU",accountCount:"账号",
    inboundOrderCount:"入库计划",outboundOrderCount:"出库单",batchCount:"库存批次",
    availableQuantity:"可用库存",expiredBatchCount:"过期批次",countTaskCount:"盘点任务",
    stockLedgerCount:"库存流水",auditLogCount:"审计记录"};
  function load(){
    var body=document.getElementById("db-body");
    body.innerHTML=loadingHtml();
    api("GET","/api/dashboard/summary").then(function(data){
      var d=(data&&data.data&&!Array.isArray(data.data))?data.data:data;
      if(!d||typeof d!=="object"){body.innerHTML=emptyHtml();return;}
      var keys=Object.keys(d).filter(function(k){return typeof d[k]==="number";});
      if(!keys.length){body.innerHTML=emptyHtml();return;}
      body.innerHTML='<div class="kpi">'+keys.map(function(k){
        return '<div class="box"><div class="num">'+esc(d[k])+'</div><div class="lbl">'+esc(labels[k]||k)+'</div></div>';
      }).join("")+'</div>';
    },function(err){
      body.innerHTML=errorHtml(err&&err.message,"db");
      var r=body.querySelector("[data-retry]");
      if(r)r.addEventListener("click",load);
    });
  }
  load();
}

function isoDate(offsetDays){
  var d=new Date();
  d.setDate(d.getDate()+(offsetDays||0));
  return d.getFullYear()+"-"+String(d.getMonth()+1).padStart(2,"0")+"-"+String(d.getDate()).padStart(2,"0");
}

function optionLabel(item){
  return (item.code||item.skuCode||item.id||"")+" · "+(item.name||item.id||"");
}

function loadChoices(){
  return Promise.all([
    api("GET","/api/warehouses?page=1&pageSize=200"),
    api("GET","/api/owners?page=1&pageSize=200"),
    api("GET","/api/skus?page=1&pageSize=200")
  ]);
}

function createDescriptor(path){
  if(path==="/admin/warehouses"){
    return {button:"新增仓库",title:"新增仓库",endpoint:"/api/warehouses",success:"仓库已创建",fields:[
      {name:"code",label:"仓库编码",required:true,placeholder:"如 WH-C"},
      {name:"name",label:"仓库名称",required:true},
      {name:"address",label:"地址"}
    ]};
  }
  if(path==="/admin/owners"){
    return {button:"新增货主",title:"新增货主",endpoint:"/api/owners",success:"货主已创建",fields:[
      {name:"code",label:"货主编码"},
      {name:"name",label:"货主名称",required:true},
      {name:"contact",label:"联系人/联系方式"}
    ]};
  }
  if(path==="/admin/skus"){
    return {button:"新增 SKU",title:"新增 SKU",endpoint:"/api/skus",success:"SKU 已创建",fields:[
      {name:"skuCode",label:"SKU 编码",required:true,placeholder:"如 SKU-4"},
      {name:"name",label:"品名",required:true},
      {name:"unit",label:"单位",placeholder:"件"},
      {name:"expiryDate",label:"有效期至",type:"date"}
    ]};
  }
  if(path==="/admin/accounts"){
    return {button:"新增账号",title:"新增账号",endpoint:"/api/accounts",success:"账号已创建",loadFields:function(){
      return loadChoices().then(function(res){
        var ws=listItems(res[0]), os=listItems(res[1]);
        var wopts=[{value:"",label:"不选择（管理员/货主可留空）"}].concat(ws.map(function(x){return {value:x.id,label:optionLabel(x)};}));
        var oopts=[{value:"",label:"不选择"}].concat(os.map(function(x){return {value:x.id,label:optionLabel(x)};}));
        return [
          {name:"username",label:"用户名",required:true},
          {name:"password",label:"密码",type:"password",required:true},
          {name:"role",label:"角色",type:"select",required:true,options:[
            {value:"admin",label:"管理员"}, {value:"supervisor",label:"仓库主管"},
            {value:"keeper",label:"仓库管理员（keeper）"}, {value:"owner",label:"货主"}
          ]},
          {name:"warehouseId",label:"所属仓库（主管/keeper 必填）",type:"select",options:wopts},
          {name:"ownerId",label:"所属货主（owner 必填）",type:"select",options:oopts}
        ];
      });
    }};
  }
  if(path==="/owner/inbound-orders"){
    return {button:"新增入库计划",title:"新增入库计划",endpoint:"/api/inbound-orders",success:"入库计划已创建",loadFields:function(){
      return loadChoices().then(function(res){
        var ws=listItems(res[0]), sk=res[2]===undefined?[]:listItems(res[2]);
        return [
          {name:"warehouseId",label:"仓库",type:"select",required:true,options:ws.map(function(x){return {value:x.id,label:optionLabel(x)};})},
          {name:"skuId",label:"SKU",type:"select",required:true,options:sk.map(function(x){return {value:x.id,label:optionLabel(x)};})},
          {name:"plannedQuantity",label:"计划数量",type:"number",required:true,value:10},
          {name:"expectedArrivalDate",label:"预计到货日期",type:"date",required:true,value:isoDate(0)}
        ];
      });
    }};
  }
  if(path==="/owner/outbound-orders"){
    return {button:"新增出库单",title:"新增出库单",endpoint:"/api/outbound-orders",success:"出库单已创建",loadFields:function(){
      return loadChoices().then(function(res){
        var ws=listItems(res[0]), sk=listItems(res[2]);
        return [
          {name:"warehouseId",label:"仓库",type:"select",required:true,options:ws.map(function(x){return {value:x.id,label:optionLabel(x)};})},
          {name:"skuId",label:"SKU",type:"select",required:true,options:sk.map(function(x){return {value:x.id,label:optionLabel(x)};})},
          {name:"quantity",label:"数量",type:"number",required:true,value:1}
        ];
      });
    }};
  }
  return null;
}

function openCreate(path,afterDone){
  var def=createDescriptor(path);
  if(!def)return;
  var fp=def.loadFields?def.loadFields():Promise.resolve(def.fields||[]);
  fp.then(function(fields){
    if(!fields)return null;
    return formModal({title:def.title,fields:fields});
  }).then(function(v){
    if(!v)return;
    return api("POST",def.endpoint,v).then(function(){
      toast(def.success||"已创建");
      if(afterDone)afterDone();
    },function(err){toast((err&&err.message)||"创建失败");});
  },function(err){toast((err&&err.message)||"加载表单失败");});
}

function renderSimpleList(role,path,title,endpoint){
  var def=createDescriptor(path);
  var tools=filterBarHtml("sl");
  if(def)tools+='<button type="button" class="primary" id="sl-new">'+esc(def.button)+'</button>';
  shell(role,path,title,tools+'<div id="sl-body">'+loadingHtml()+'</div>');
  var newBtn=document.getElementById("sl-new");
  if(newBtn)newBtn.addEventListener("click",function(){openCreate(path,load);});
  function load(){
    var body=document.getElementById("sl-body");
    body.innerHTML=loadingHtml();
    api("GET",endpoint).then(function(data){
      var items=listItems(data);
      var kw=String((document.getElementById("sl-kw")||{}).value||"").trim().toLowerCase();
      if(kw)items=items.filter(function(it){
        return Object.keys(it).some(function(c){return String(it[c]==null?"":it[c]).toLowerCase().indexOf(kw)>=0;});
      });
      if(!items.length){body.innerHTML=emptyHtml();return;}
      var cols=Object.keys(items[0]).filter(function(c){return c!=="passwordHash";}).slice(0,6);
      var extra=(path==="/owner/outbound-orders"||path==="/owner/inbound-orders");
      var head='<thead><tr>'+cols.map(function(c){return '<th>'+esc(c)+'</th>';}).join("")+(extra?'<th>操作</th>':'')+'</tr></thead>';
      var rows=items.map(function(it){
        var ops="";
        if(path==="/owner/outbound-orders")ops='<button type="button" class="primary" data-detail="'+esc(it.id)+'">查看/分配</button>';
        if(path==="/owner/inbound-orders"&&(String(it.status||"")==="created"||String(it.status||"")==="pending"))ops='<button type="button" class="danger" data-cancel="'+esc(it.id)+'">取消</button>';
        return '<tr>'+cols.map(function(c){return '<td>'+esc(it[c]==null?"":it[c])+'</td>';}).join("")+(extra?'<td>'+ops+'</td>':'')+'</tr>';
      }).join("");
      body.innerHTML='<div class="tablewrap"><table>'+head+'<tbody>'+rows+'</tbody></table></div>';
      body.querySelectorAll("button[data-detail]").forEach(function(b){
        b.addEventListener("click",function(){navigate("/owner/outbound-orders/"+encodeURIComponent(b.getAttribute("data-detail")));});
      });
      body.querySelectorAll("button[data-cancel]").forEach(function(b){
        b.addEventListener("click",function(){
          b.disabled=true;
          api("POST","/api/inbound-orders/"+encodeURIComponent(b.getAttribute("data-cancel"))+"/cancel",{}).then(function(){
            toast("入库计划已取消");load();
          },function(err){b.disabled=false;toast((err&&err.message)||"取消失败");});
        });
      });
    },function(err){
      body.innerHTML=errorHtml(err&&err.message,"sl");
      var r=body.querySelector("[data-retry]");
      if(r)r.addEventListener("click",load);
    });
  }
  document.getElementById("sl-refresh").addEventListener("click",load);
  document.getElementById("sl-go").addEventListener("click",load);
  load();
}

function render(){
  var path=location.pathname;
  var user=getUser();
  var role=normRole(user&&user.role);
  if(path==="/login"){renderLogin();return;}
  if(!getToken()||!user){history.replaceState({},"","/login");renderLogin();return;}
  if(path==="/"||path===""){history.replaceState({},"",HOME[role]||"/login");render();return;}

  if(role==="admin"){
    if(path==="/admin/dashboard"){renderDashboard(role,path,"汇总");return;}
    if(path==="/admin/warehouses"){renderSimpleList(role,path,"仓库","/api/warehouses?page=1&pageSize=200");return;}
    if(path==="/admin/owners"){renderSimpleList(role,path,"货主","/api/owners?page=1&pageSize=200");return;}
    if(path==="/admin/skus"){renderSimpleList(role,path,"SKU","/api/skus?page=1&pageSize=200");return;}
    if(path==="/admin/accounts"){renderSimpleList(role,path,"账号","/api/accounts?page=1&pageSize=200");return;}
    if(path==="/admin/audit"){renderSimpleList(role,path,"审计","/api/audit-logs?page=1&pageSize=200");return;}
  }
  if(role==="supervisor"){
    if(path==="/supervisor/dashboard"){renderDashboard(role,path,"本仓看板");return;}
    if(path==="/supervisor/inventory"){renderBatchesPage(role,path,"库存批次","");return;}
    if(path==="/supervisor/count-tasks"){renderCountTasks();return;}
    if(path.indexOf("/supervisor/count-tasks/")===0){renderCountTaskDetail(decodeURIComponent(path.split("/").pop()));return;}
    if(path==="/supervisor/expired-batches"){renderBatchesPage(role,path,"过期批次","&expired=true");return;}
    if(path==="/supervisor/audit"){renderSimpleList(role,path,"审计","/api/audit-logs?page=1&pageSize=200");return;}
    if(path==="/supervisor/statistics"){renderDashboard(role,path,"统计");return;}
  }
      if(role==="operator"){
        if(path==="/operator/tasks"){renderOperatorTasks();return;}
        if(path.indexOf("/operator/count-tasks/")===0){renderCountTaskDetail(decodeURIComponent(path.split("/").pop()));return;}
      }
  if(role==="owner"){
    if(path==="/owner/dashboard"){renderDashboard(role,path,"我的看板");return;}
    if(path==="/owner/inventory"){renderBatchesPage(role,path,"我的库存","");return;}
    if(path==="/owner/batches"){renderBatchesPage(role,path,"我的批次","");return;}
    if(path==="/owner/inbound-orders"){renderSimpleList(role,path,"入库计划","/api/inbound-orders?page=1&pageSize=200");return;}
    if(path==="/owner/outbound-orders"){renderSimpleList(role,path,"出库单","/api/outbound-orders?page=1&pageSize=200");return;}
    if(path.indexOf("/owner/outbound-orders/")===0){renderOutboundDetail(decodeURIComponent(path.split("/").pop()));return;}
    if(path==="/owner/stock-ledger"){renderSimpleList(role,path,"库存流水","/api/stock-ledger?page=1&pageSize=200");return;}
  }
  shell(role,path,"页面不存在",'<div class="state">未找到或无权访问</div>');
}

render();
})();
</script>
</body>
</html>
"""
