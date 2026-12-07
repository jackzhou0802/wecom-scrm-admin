/* ================================================================
   企微 SCRM 管理壳 · 主脚本（原生 JS，无依赖）
   - 壳：一级图标栏 + 二级菜单 + 多 Tab 页签 + 全局提示/弹窗
   - 页面：部门与门店 / 同步任务管理 / 用户管理（配置页逻辑见 config-page.js）
   - W2 登录鉴权：token 存 sessionStorage；请求携带 Bearer token；
     401 跳登录页；/me 权限点控制菜单显隐
   - W3 用户管理：admin 专属页（system:user:read 控制菜单显隐）；
     部门/成员/任务列表由后端 SQL 层按可见域过滤，前端原样展示
   ================================================================ */
"use strict";

var SYNC_API = "/api/v1/wecom/sync";
var AUTH_API = "/api/v1/auth";
var USERS_API = "/api/v1/auth/users";
var ROLES_API = "/api/v1/auth/roles";
var CUST_API = "/api/v1/wecom/customers";
var TAG_API = "/api/v1/wecom/tags";
var REPORT_API = "/api/v1/wecom/reports";
var GROUP_API = "/api/v1/wecom/groups";
var MSG_API = "/api/v1/wecom/msg-tasks";
var MOMENT_API = "/api/v1/wecom/moments";
var STAT_API = "/api/v1/wecom/stats";
var DASH_API = "/api/v1/wecom/dashboard";   // V1.0 工作台首页
var DQ_API = "/api/v1/wecom/data-quality";  // V1.05 FR-DQ-001 数据质量监控页
var AUDIT_API = "/api/v1/wecom/audit";      // V1.0 操作审计台账
var ALERT_RULES_API = "/api/v1/wecom/alert-rules";
var ALERTS_API = "/api/v1/wecom/alerts";
var TRANSFER_API = "/api/v1/wecom/transfers";
var CONTACT_WAY_API = "/api/v1/wecom/contact-ways";
var ARCHIVE_API = "/api/v1/wecom/chatarchive";

/* ---------- 登录态（W2） ---------- */
var TOKEN = sessionStorage.getItem("scrm_token") || "";
var ME = null;  // /me 响应：{user:{...}, perms:[...]}

function gotoLogin(){
  sessionStorage.removeItem("scrm_token");
  sessionStorage.removeItem("scrm_user");
  location.replace("login.html");
}

function $(id){ return document.getElementById(id); }
function esc(s){ return String(s == null ? "" : s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;"); }
function fmtTime(s){
  if(!s) return "-";
  var d = new Date(s);
  function p(n){ return n < 10 ? "0"+n : ""+n; }
  return d.getFullYear()+"-"+p(d.getMonth()+1)+"-"+p(d.getDate())+" "+p(d.getHours())+":"+p(d.getMinutes())+":"+p(d.getSeconds());
}

/* ---------- 全局提示 Message ---------- */
function showMsg(text, type){
  type = type || "success";
  var w = $("msgwrap");
  /* 同 文案+type 去重：已有同款提示时仅重置其淡出计时，不追加新节点（防连点堆叠） */
  var exist = null;
  Array.prototype.forEach.call(w.children, function(m){
    if(m.classList.contains(type) && m.textContent === text){ exist = m; }
  });
  if(exist){
    clearTimeout(exist._msgTimer); clearTimeout(exist._rmTimer);
    exist.style.transition = ""; exist.style.opacity = "";
    exist._msgTimer = setTimeout(function(){
      exist.style.transition = "opacity .3s"; exist.style.opacity = "0";
      exist._rmTimer = setTimeout(function(){ exist.remove(); }, 300);
    }, 1800);
    return;
  }
  var d = document.createElement("div");
  d.className = "msg " + type;
  d.innerHTML = '<svg class="ico"><use href="#i-' + (type === "success" ? "ok" : "warn") + '"/></svg>' + esc(text);
  w.appendChild(d);
  d._msgTimer = setTimeout(function(){
    d.style.transition = "opacity .3s"; d.style.opacity = "0";
    d._rmTimer = setTimeout(function(){ d.remove(); }, 300);
  }, 1800);
}

/* ---------- 弹窗 ---------- */
/* 3.3 详情抽屉焦点管理：打开时焦点移入内容区，关闭后还原到触发元素 */
var drawerLastFocus = null;
function openModal(id){
  var el = $(id); if(!el) return;
  if(id === "m-custdetail") drawerLastFocus = document.activeElement;
  el.classList.add("open");
  if(id === "m-custdetail"){
    var bd = $("cust-detail-body");
    if(bd && bd.focus) bd.focus({ preventScroll: true });
  }
}
function closeModal(id){
  var el = $(id); if(!el) return;
  el.classList.remove("open");
  if(id === "m-custdetail" && drawerLastFocus && document.contains(drawerLastFocus)){
    if(drawerLastFocus.focus) drawerLastFocus.focus({ preventScroll: true });
    drawerLastFocus = null;
  }
}
/* Esc / 点击遮罩关闭抽屉；仅当抽屉是最上层遮罩时响应，避免误关其它弹窗 */
document.addEventListener("keydown", function(e){
  if(e.key !== "Escape") return;
  var masks = document.querySelectorAll(".mask.open");
  if(!masks.length) return;
  var top = masks[masks.length - 1];
  if(top.id === "m-custdetail") closeModal("m-custdetail");
});
$("m-custdetail").addEventListener("click", function(e){
  if(e.target === this) closeModal("m-custdetail");
});
Array.prototype.forEach.call(document.querySelectorAll(".mask"), function(m){
  m.addEventListener("click", function(e){ if(e.target === m) m.classList.remove("open"); });
});

/* ---------- 按钮 loading ---------- */
function btnLoading(btn, on, loadingText){
  if(on){
    btn.dataset.text = btn.textContent;
    btn.classList.add("loading"); btn.disabled = true;
    if(loadingText) btn.childNodes[btn.childNodes.length-1].textContent = loadingText;
  }else{
    btn.classList.remove("loading"); btn.disabled = false;
    if(loadingText) btn.childNodes[btn.childNodes.length-1].textContent = btn.dataset.text;
  }
}

/* ---------- fetch 封装（错误信息安全，不回显敏感内容） ---------- */
async function api(method, url, body){
  var opts = { method: method, headers: {} };
  if(body !== undefined){
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  if(TOKEN) opts.headers["Authorization"] = "Bearer " + TOKEN;
  var r = await fetch(url, opts);
  if(r.status === 401){
    // 会话过期/吊销 → 跳登录页（不再提示错误详情，避免敏感信息回显）
    gotoLogin();
    throw new Error("登录已过期");
  }
  if(!r.ok){
    var msg = "HTTP " + r.status;
    var errData = null;
    try{
      var err = await r.json();
      errData = err.detail;
      if(typeof err.detail === "string") msg = err.detail;
      else if(Array.isArray(err.detail) && err.detail[0] && err.detail[0].msg) msg = err.detail[0].msg;
      else if(err.detail && typeof err.detail === "object" && err.detail.message) msg = err.detail.message;
    }catch(e){ /* 非 JSON 响应 */ }
    var e2 = new Error(msg);
    e2.status = r.status;   // W7：409 频控风险等需要按状态码分支处理
    e2.data = errData;
    throw e2;
  }
  return r.json();
}

/* ================================================================
   壳：菜单与多 Tab 页签
   ================================================================ */
var MODULES = {
  alertwall: { name: "预警大屏", subs: [
    { page: "alertscreen", name: "风险总览大屏", perm: "wecom:alert:read" }
  ]},
  cust: { name: "客户管理", subs: [
    { page: "cust", name: "客户列表", perm: "wecom:customer:read" },
    { page: "groups", name: "客户群管理", perm: "wecom:group:read" },
    { page: "tags", name: "企业标签库", perm: "wecom:tag:read" }
  ]},
  msg: { name: "触达运营", subs: [
    { page: "msglist", name: "群发任务", perm: "wecom:msg:read" },
    { page: "momentlist", name: "朋友圈", perm: "wecom:moment:read" },
    { page: "momentdaily", name: "朋友圈门店日报", perm: "wecom:stat:read" }
  ]},
  stat: { name: "数据统计", subs: [
    { page: "dashboard", name: "工作台首页", perm: "wecom:stat:read" },
    { page: "dataq", name: "数据质量", perm: "wecom:stat:read" },
    { page: "statboard", name: "统计看板", perm: "wecom:stat:read" },
    { page: "alertboard", name: "预警看板", perm: "wecom:alert:read" },
    { page: "alert", name: "预警中心", perm: "wecom:alert:read" },
    { page: "operalert", name: "操作预警", perm: "wecom:alertcenter:read" }
  ]},
  operlog: { name: "操作日志", subs: [
    { page: "operlog", name: "成员操作日志", perm: "wecom:operlog:read" }
  ]},
  transfer: { name: "客户分配", subs: [
    { page: "transfers", name: "客户分配", perm: "wecom:transfer:read" },
    { page: "contactway", name: "获客活码", perm: "wecom:contactway:config" }
  ]},
  org: { name: "组织权限", subs: [
    { page: "orgchart", name: "组织架构", perm: "wecom:dept:read" },
    { page: "dept", name: "部门与门店", perm: "wecom:dept:read" }
  ]},
  sys: { name: "系统管理", subs: [
    { page: "config", name: "企微接入配置", perm: "wecom:config:read" },
    // { page: "archive", name: "会话存档", perm: "wecom:chatarchive:config" },  // 会话存档停用（暂无需求）：菜单不渲染；恢复时取消本处与路由钩子/后端 main.py 各注释点
    { page: "sync",  name: "同步任务管理", perm: "wecom:sync:read" },
    { page: "users", name: "用户管理", perm: "system:user:read" },
    { page: "roles", name: "角色权限配置", perm: "system:role:read" },
    { page: "audit", name: "操作审计", perm: "system:audit:read" },
    { page: "dbconfig", name: "数据库连接", perm: "system:dbconfig:read" },
    // { page: "reports", name: "报表订阅", perm: "wecom:report:manage" }, // 报表订阅停用（用户裁决 2026-12-02「不加定时发送邮件」，恢复时取消注释）
    { page: "events", name: "客户变更事件", perm: "system:dbconfig:read" }
  ]}
};

/* 权限点过滤：无权限的菜单项隐藏（本阶段落地：无 wecom:config:read
   则隐藏「企微接入配置」，无任何子项则隐藏整个一级模块） */
function filterModulesByPerms(){
  if(!ME || !ME.perms) return;
  var perms = ME.perms;
  Object.keys(MODULES).forEach(function(k){
    MODULES[k].subs = MODULES[k].subs.filter(function(s){ return !s.perm || perms.indexOf(s.perm) >= 0; });
  });
}

function hasAnyModule(){
  return Object.keys(MODULES).some(function(k){ return MODULES[k].subs.length > 0; });
}

/* ---------- 动态门店菜单：每家门店一个独立子菜单/页面（store-<dept_id>） ---------- */
var DYN_PAGES = {};   // page → { name, mod, section }；section 共用 page-stores
function registerStorePages(items){
  Object.keys(DYN_PAGES).forEach(function(k){ delete DYN_PAGES[k]; });
  /* 先清掉旧门店项（store-options 变化时重注册） */
  MODULES.stat.subs = MODULES.stat.subs.filter(function(s){ return String(s.page).indexOf("store-") !== 0; });
  (items || []).forEach(function(s){
    var page = "store-" + s.dept_id;
    DYN_PAGES[page] = { name: s.name || ("部门 #" + s.dept_id), mod: "stat", section: "page-stores" };
    MODULES.stat.subs.push({ page: page, name: s.name || ("部门 #" + s.dept_id) });
  });
}
function pageSectionId(page){
  return DYN_PAGES[page] ? DYN_PAGES[page].section : "page-" + page;
}

var openTabs = [];   // [{page, name}]
var activePage = "dept";

/* ---------- D2 页签体系（规范 §5.1）：固定首页签 + sessionStorage 持久化 + 溢出滚动 ---------- */
var TABS_KEY = "scrm.tabs";   // 会话级：{tabs:[{page,name}], active:page}，关浏览器即清空
/* 页签栏可见页签数上限（含恒置最左、不可关闭的固定首页签）：打开新菜单页导致超限
   时，按打开顺序从最前面自动关闭，恒不淘汰当前激活页与固定首页签（2026-12-02）。 */
var TAB_MAX_VISIBLE = 5;

function dashboardPinned(){   /* 有统计权限才有「工作台首页」，此时首页签固定置最左、不可关闭 */
  return !!(ME && ME.perms && ME.perms.indexOf("wecom:stat:read") >= 0);
}

/* renderTabs 实际渲染出的可见页签数（与 renderTabs 的 list 组装口径保持一致） */
function visibleTabCount(){
  var pin = dashboardPinned();
  var n = pin ? 1 : 0;   /* 固定首页签恒显示，无论 openTabs 中是否有 dashboard 条目 */
  openTabs.forEach(function(t){
    if(pin && t.page === "dashboard") return;   /* pin 时 openTabs 里的 dashboard 不重复渲染 */
    n += 1;
  });
  return n;
}

/* 页签封顶：超限则从最早打开的页签起依次淘汰（FIFO），保底退出防死循环 */
function trimTabs(){
  while(visibleTabCount() > TAB_MAX_VISIBLE){
    var idx = -1;
    for(var i = 0; i < openTabs.length; i++){
      var t = openTabs[i];
      if(t.page === activePage) continue;                             /* 当前刚打开的页签不淘汰 */
      if(dashboardPinned() && t.page === "dashboard") continue;       /* 固定首页签对应条目删了不减少可见数 */
      idx = i; break;
    }
    if(idx < 0) break;
    openTabs.splice(idx, 1);
  }
}
function pageAccessible(page){   /* 页面是否存在于（权限过滤后的）菜单，用于恢复页签时校验 */
  var ok = false;
  Object.keys(MODULES).forEach(function(k){
    MODULES[k].subs.forEach(function(s){ if(s.page === page) ok = true; });
  });
  /* 门店动态页：菜单项由 store-options 异步注册，恢复时按前缀放行，openTab 仍会二次校验 */
  if(!ok && DYN_PAGES[page]) ok = true;
  return ok;
}
function saveTabs(){
  try{ sessionStorage.setItem(TABS_KEY, JSON.stringify({ tabs: openTabs, active: activePage })); }catch(e){ /* 隐私模式降级内存态 */ }
}
function loadTabs(){   /* 登录后恢复会话内页签；逐签校验权限，无有效记录返回 null */
  var saved = null;
  try{ saved = JSON.parse(sessionStorage.getItem(TABS_KEY) || "null"); }catch(e){ saved = null; }
  if(!saved || !saved.tabs || !saved.tabs.length) return null;
  var restored = [];
  saved.tabs.forEach(function(t){
    if(t && t.page && (pageAccessible(t.page) || String(t.page).indexOf("store-") === 0)) restored.push(t);
  });
  if(!restored.length) return null;
  openTabs = restored;
  return (saved.active && pageAccessible(saved.active)) ? saved.active : restored[0].page;
}

/* ---------- D1 方案二：单栏手风琴侧栏（208px 石墨，单组展开） ---------- */
var MOD_ICONS = { alertwall:"i-screen", cust:"i-user", msg:"i-send", stat:"i-chart", operlog:"i-doc", transfer:"i-doc", org:"i-org", sys:"i-gear" };
var snOpenMod = null;   // 当前展开的模块 key

function renderSidenav(){
  var box = $("sn-groups"); box.innerHTML = "";
  Object.keys(MODULES).forEach(function(k){
    var m = MODULES[k];
    if(!m.subs.length) return;   // 无权限子项的模块整组隐藏（沿用旧过滤语义）
    var g = document.createElement("div");
    g.className = "sn-group" + (k === snOpenMod ? " open" : "");
    g.dataset.mod = k;
    var hd = document.createElement("div");
    hd.className = "sn-hd";
    hd.innerHTML = '<svg class="ico"><use href="#' + (MOD_ICONS[k] || "i-doc") + '"/></svg>'
      + '<span class="sn-name">' + esc(m.name) + '</span><span class="ar">▶</span>';
    hd.onclick = function(){
      /* 再点已展开的组头 → 收起（不切页、不跳页，当前页面保持） */
      if(g.classList.contains("open")){
        snOpenMod = null;
        g.classList.remove("open");
        return;
      }
      snOpenMod = k;
      Array.prototype.forEach.call(box.children, function(c){
        c.classList.toggle("open", c === g);
      });
      /* 首页已置顶为独立项：组首项若为 dashboard 必须顺延到下一个子页，
         否则 openTab("dashboard") 触发首页特判收起所有组，本组子菜单永远展不开 */
      var first = null;
      for (var i = 0; i < m.subs.length; i++) {
        if (m.subs[i].page !== "dashboard") { first = m.subs[i]; break; }
      }
      if(first) openTab(first.page);   /* 沿用旧习惯：点模块进第一个页面 */
    };
    var body = document.createElement("div");
    body.className = "sn-body";
    function makeItem(pg, name){
      var it = document.createElement("div");
      it.className = "sn-item" + (activePage === pg ? " active" : "");
      it.textContent = name; it.dataset.page = pg;
      it.onclick = function(){ openTab(pg); };
      return it;
    }
    function appendDynStore(){   /* stat 模块：门店子项插在「预警中心」之前 */
      Object.keys(DYN_PAGES).forEach(function(pg){
        if(DYN_PAGES[pg].mod !== k) return;
        body.appendChild(makeItem(pg, DYN_PAGES[pg].name));
      });
    }
    m.subs.forEach(function(s){
      if(s.page === "dashboard") return;   /* 首页已置顶为独立项（#sn-home），组内不重复渲染 */
      if(k === "stat" && s.page === "alert") appendDynStore();
      body.appendChild(makeItem(s.page, s.name));
    });
    var hasAlert = m.subs.some(function(s){ return s.page === "alert"; });
    if(!hasAlert) appendDynStore();   /* 兜底：仅当预警项不在/无 alert 权限时门店项才在此渲染（防重复插入） */
    g.appendChild(hd); g.appendChild(body);
    box.appendChild(g);
  });
  var home = $("sn-home");
  if(home) home.classList.toggle("active", activePage === "dashboard");
}

/* 页面切换后同步侧栏：展开所在组 + 高亮当前项 */
function setSidenavActive(mod, page){
  var home = $("sn-home");
  if(page === "dashboard"){   /* 首页置顶：高亮独立首页项，不展开任何组 */
    snOpenMod = null;
    if(home) home.classList.add("active");
    Array.prototype.forEach.call($("sn-groups").children, function(g){
      g.classList.remove("open");
      Array.prototype.forEach.call(g.querySelectorAll(".sn-item"), function(it){
        it.classList.remove("active");
      });
    });
    return;
  }
  snOpenMod = mod;
  if(home) home.classList.remove("active");
  var box = $("sn-groups"); if(!box) return;
  Array.prototype.forEach.call(box.children, function(g){
    g.classList.toggle("open", g.dataset.mod === mod);
    Array.prototype.forEach.call(g.querySelectorAll(".sn-item"), function(it){
      it.classList.toggle("active", it.dataset.page === page);
    });
  });
}

function openTab(page){
  var found = null, mod = null;
  Object.keys(MODULES).forEach(function(k){
    MODULES[k].subs.forEach(function(s){ if(s.page === page){ found = s; mod = k; } });
  });
  if(!found && DYN_PAGES[page]){ found = { page: page, name: DYN_PAGES[page].name }; mod = DYN_PAGES[page].mod; }
  if(!found) return;
  if(openTabs.every(function(t){ return t.page !== page; })) openTabs.push({ page: page, name: found.name });
  activePage = page;
  trimTabs();          /* 页签封顶 5 个：超限自动关最前面的（当前激活页与固定首页签保留） */
  saveTabs();
  renderTabs();
  Array.prototype.forEach.call(document.querySelectorAll(".page"), function(p){
    p.classList.toggle("active", p.id === pageSectionId(page));
  });
  setSidenavActive(mod, page);
  $("crumb").innerHTML = page === "dashboard" ? "首页" : ("首页 / <b>" + esc(MODULES[mod].name) + " / " + esc(found.name) + "</b>");
  onPageShown(page);
}

function renderTabs(){
  var bar = $("tabbar"); bar.innerHTML = "";
  var pin = dashboardPinned();
  /* 统一渲染列表：固定首页签恒置最左（无论是否在 openTabs 中），其余按打开顺序 */
  var dashEntry = null;
  openTabs.forEach(function(t){ if(t.page === "dashboard") dashEntry = t; });
  var list = [];
  if(pin) list.push(dashEntry || { page: "dashboard", name: "首页" });
  openTabs.forEach(function(t){ if(!(pin && t.page === "dashboard")) list.push(t); });
  list.forEach(function(t){
    var el = document.createElement("div");
    var fixed = pin && t.page === "dashboard";
    if(fixed) el.dataset.fixed = "1";
    el.className = "tab" + (activePage === t.page ? " active" : "");
    el.setAttribute("role", "tab"); el.setAttribute("aria-selected", activePage === t.page ? "true" : "false");
    el.innerHTML = "<span>" + esc(t.name) + "</span>"
      + ((openTabs.length > 1 && !fixed) ? '<span class="tx" data-page="' + t.page + '">×</span>' : "");
    el.onclick = function(e){
      if(e.target.classList && e.target.classList.contains("tx")){ closeTab(t.page); }
      else openTab(t.page);
    };
    bar.appendChild(el);
    if(activePage === t.page){   /* 激活签滚入可视区（溢出时点新签自动对位，§5.1-4） */
      var r = el.getBoundingClientRect(), br = bar.getBoundingClientRect();
      if(r.left < br.left) bar.scrollLeft -= (br.left - r.left + 8);
      else if(r.right > br.right) bar.scrollLeft += (r.right - br.right + 8);
    }
  });
  updateTabArrows();
}

/* 溢出滚动箭头显隐：左箭头看 scrollLeft，右箭头看剩余宽度（§6.3：overflow-x:auto 兜底已内建） */
function updateTabArrows(){
  var bar = $("tabbar"), lf = $("tab-left"), rt = $("tab-right");
  if(!bar || !lf || !rt) return;
  var ovf = bar.scrollWidth > bar.clientWidth + 1;
  lf.classList.toggle("show", ovf && bar.scrollLeft > 1);
  rt.classList.toggle("show", ovf && bar.scrollLeft < bar.scrollWidth - bar.clientWidth - 1);
}

function closeTab(page){
  if(dashboardPinned() && page === "dashboard") return;   /* 固定首页签不可关闭 */
  if(openTabs.length <= 1) return;
  var idx = -1;
  openTabs.forEach(function(t, i){ if(t.page === page) idx = i; });
  if(idx < 0) return;
  openTabs.splice(idx, 1);
  saveTabs();
  if(activePage === page){
    var next = openTabs[Math.min(idx, openTabs.length - 1)];
    openTab(next.page);   /* 关闭当前激活签 → 切右邻（无右侧则左侧），§5.1-3 */
  }else{
    renderTabs();
  }
}

/* 页签溢出箭头：点击滚动 ±240px；容器滚动/窗口缩放时刷新箭头显隐 */
(function(){
  var bar = $("tabbar"), lf = $("tab-left"), rt = $("tab-right");
  if(!bar || !lf || !rt) return;
  lf.onclick = function(){ bar.scrollBy({ left: -240, behavior: "smooth" }); };
  rt.onclick = function(){ bar.scrollBy({ left: 240, behavior: "smooth" }); };
  bar.addEventListener("scroll", updateTabArrows);
  window.addEventListener("resize", updateTabArrows);
})();

/* 页面首次/切换显示时按需刷新 */
function onPageShown(page){
  if(page === "cust"){ loadCustomers(); loadCustFilterOptions(); }
  if(page === "groups"){ loadGroups(); loadGroupFilterOptions(); }
  if(page === "msglist"){ loadMsgTasks(); }
  /* 朋友圈：进页加载列表 + 预警区块，成功且有创建权限时 fire-and-forget 对账一次（P-01-A4） */
  if(page === "momentlist"){
    loadMoments().then(function(ok){ if(ok && canCreateMoment()){ syncMomentList(true); } });
    loadMomentAlerts();   /* feat/moment-alert-dashboard：数据预警区块 */
  }
  if(page === "dashboard"){ loadDashboard(); }  /* V1.0 工作台首页 */
  if(page === "dataq"){ loadDataQuality(); }  /* V1.05 FR-DQ-001：数据质量监控页 */
  if(page === "statboard"){ loadStatBoard(); }
  if(page === "momentdaily"){ loadMomentDaily(); }  /* feat/moment-store-daily：朋友圈门店日报 */
  if(page && String(page).indexOf("store-") === 0){ loadStoreDetail(parseInt(String(page).slice(6), 10)); }
  if(page === "alertboard"){ loadAlertBoard(); }  /* feat/alert-board-v2：统一预警看板（逻辑见 alert-board.js） */
  if(page === "alertscreen"){ loadAlertBoard(); abEnterScreen(); }  /* feat/alert-board-screen：预警大屏独立页（进页即全屏） */
  if(page === "alert"){ loadAlertCenter(); }
  if(page === "operlog"){ loadOperLogBoard(); }  /* N1 M2：成员操作日志看板 */
  if(page === "operalert"){ loadOperAlertCenter(); }  /* P1 轻量操作预警独立页 */
  if(page === "transfers"){ loadTransferSummary(); loadTransferPool(); loadTransferRecords(); }
  if(page === "contactway"){ loadContactWays(); }
  if(page === "tags"){ loadTagLibStores(); loadTagLib(); }
  if(page === "orgchart"){ loadOrgChart(); }
  if(page === "dept"){ loadDepartments(); loadMembers(1); }
  if(page === "sync"){
    loadSyncTasks(); loadDeltaLatest(); loadSchedJobs();
    startSyncStream();  // P2：进入 sync 页面启动 SSE 推送
  }else{
    stopSyncStream();   // P2：离开 sync 页面关闭 SSE
  }
  if(page === "config"){ if(!configPageLoaded){ configPageLoaded = true; initConfigPage(); } }
  // if(page === "archive"){ loadArchiveConfig(); loadArchiveMembers(1); }  // 会话存档停用：路由不再加载存档页数据
  if(page === "users"){ loadRoleOptions(); loadUsers(); }
  if(page === "roles"){ loadRoleCatalog(); loadRoles(); }
  if(page === "audit"){ loadAudit(); }  /* V1.0 操作审计台账 */
  if(page === "reports"){ loadReports(); }  /* V1.2-3 FR-REPORT-001：报表订阅 */
  if(page === "dbconfig"){ loadDbConfigs(); }
  if(page === "events"){ loadEvents(); }
}

/* ---------- 工作台首页（V1.0：聚合 KPI 快照 + 未处理预警 + 任务健康） ---------- */
async function loadDashboard(){
  try{
    var data = await api("GET", DASH_API + "/summary");
    $("dash-snap").textContent = data.snapshot_date
      ? ("快照：" + data.snapshot_date) : "快照：暂无（每日 06:00 固化）";
    var kpiMap = {};
    (data.kpis || []).forEach(function(k){ kpiMap[k.key] = k.value; });
    Array.prototype.forEach.call(document.querySelectorAll("#dash-kpis .kpi-num"), function(el){
      var v = kpiMap[el.dataset.k];
      el.textContent = (v != null) ? fmtNum(v) : "—";
    });
    renderDashAlerts(data.alerts || []);
    renderDashTask(data.task_health || {}, data.alert_pending_total || 0);
  }catch(e){
    $("dash-alerts").innerHTML = '<div class="empty">加载失败：' + esc(e.message) + '</div>';
  }
}
function renderDashAlerts(alerts){
  var box = $("dash-alerts");
  if(!alerts.length){ box.innerHTML = '<div class="empty">暂无未处理预警</div>'; return; }
  box.innerHTML = alerts.map(function(a){
    var lv = a.level === "high" ? '<span class="tag danger">高</span>'
      : (a.level === "mid" ? '<span class="tag warning">中</span>' : '<span class="tag primary">低</span>'); /* 3.4：P3 提示用主色，不再用灰 */
    var src = a.source === "moment" ? "朋友圈" : (a.source === "w8" ? "预警规则" : "操作");
    /* 行 class 带严重度（dash-lv-high/mid/low），供左侧色条着色 */
    var lvCls = (a.level === "high" || a.level === "mid" || a.level === "low") ? (" dash-lv-" + a.level) : "";
    return '<div class="dash-row' + lvCls + '">'
      + '<div class="dash-row-main">' + esc(a.title) + ' <span class="cell-sub">[' + src + ']</span></div>'
      + '<div class="dash-row-right">' + lv + ' <span class="cell-sub">' + (a.created_time ? fmtTime(a.created_time) : "—") + '</span></div>'
      + '</div>';
  }).join("");
}
function renderDashTask(th, pendingTotal){
  var box = $("dash-task");
  var failed = (th.failed_today || 0) > 0
    ? '<span class="tag danger">今日失败 ' + th.failed_today + ' 个</span>'
    : '<span class="tag success">今日无失败</span>';
  /* V1.05 FR-OPS-002：部分失败黄色档（partial 不触发失败告警，但需可见） */
  var partial = (th.partial_today || 0) > 0
    ? '<span class="tag warning">今日部分失败 ' + th.partial_today + ' 个</span>'
    : '<span class="tag success">无部分失败</span>';
  /* V1.05 FR-ALERT-001：未处置预警总数（pending/claimed 三源合计） */
  var pend = (pendingTotal || 0) > 0
    ? '<span class="tag warning">待处置 ' + pendingTotal + ' 条</span>'
    : '<span class="tag success">无待处置</span>';
  /* 标签/值左右对齐（.dash-task-line flex 布局） */
  box.innerHTML = '<div class="dash-task-line"><span class="tk-label">同步任务状态</span><span class="tk-val">' + failed + '</span></div>'
    + '<div class="dash-task-line"><span class="tk-label">今日部分失败</span><span class="tk-val">' + partial + '</span></div>'
    + '<div class="dash-task-line"><span class="tk-label">未处置预警</span><span class="tk-val">' + pend + '</span></div>'
    + '<div class="dash-task-line"><span class="tk-label">运行中</span><span class="tk-val">' + (th.running || 0) + ' 个任务</span></div>'
    + '<div class="dash-task-line"><span class="tk-label">最近成功</span><span class="tk-val">' + (th.last_success_time ? fmtTime(th.last_success_time) : "—") + '</span></div>';
}
$("btn-dash-refresh").onclick = function(){ loadDashboard(); };

/* ---------- 数据质量监控页（V1.05 FR-DQ-001：一页五块，只展示与计数不自动修复） ---------- */
function dqStatusTag(st){
  if(st === "success") return '<span class="tag success">成功</span>';
  if(st === "failed") return '<span class="tag danger">失败</span>';
  if(st === "partial") return '<span class="tag warning">部分失败</span>';
  if(st === "running") return '<span class="tag primary">运行中</span>';
  return st ? '<span class="tag neutral">' + esc(st) + '</span>' : '<span class="cell-sub">—</span>';
}
async function loadDataQuality(){
  $("tb-dq-sync").innerHTML = '<tr><td colspan="7"><div class="empty">加载中…</div></td></tr>';
  $("tb-dq-full").innerHTML = '<tr><td colspan="4"><div class="empty">加载中…</div></td></tr>';
  $("tb-dq-miss").innerHTML = '<tr><td colspan="4"><div class="empty">加载中…</div></td></tr>';
  $("dq-cov").innerHTML = '<div class="empty">加载中…</div>';
  try{
    var data = await api("GET", DQ_API + "/summary");
    renderDataQuality(data);
  }catch(e){
    $("tb-dq-sync").innerHTML = '<tr><td colspan="7"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}
function renderDataQuality(data){
  $("dq-gen").textContent = "生成时间：" + fmtTime(data.generated_at);
  /* ① 客户归属率 */
  var attr = data.attribution || {};
  $("dq-attr-rate").textContent = (attr.attribution_rate != null) ? attr.attribution_rate + "%" : "—";
  $("dq-attr-sub").textContent = "有效 " + fmtNum(attr.customer_active || 0) + " / 全部 " + fmtNum(attr.customer_total || 0)
    + "（未归属 " + fmtNum(attr.customer_inactive || 0) + "）";
  /* ③ 快照覆盖 */
  var cov = data.snapshot_coverage || {};
  $("dq-cov-rate").textContent = (cov.coverage_rate != null) ? cov.coverage_rate + "%" : "—";
  $("dq-cov-sub").textContent = cov.first_date
    ? ("已固化 " + cov.days_covered + " / 应覆盖 " + cov.expected_days + " 天")
    : "暂无快照（每日 06:00 固化 T-1）";
  /* ② 近 7 天整体成功率（按任务运行次数加权合计） */
  var sync = data.sync_health || [];
  var t7 = 0, s7 = 0;
  sync.forEach(function(j){ t7 += (j.total_7d || 0); s7 += (j.success_7d || 0); });
  $("dq-rate7").textContent = t7 > 0 ? (Math.round(s7 * 1000 / t7) / 10) + "%" : "—";
  $("dq-rate7-sub").textContent = "成功 " + fmtNum(s7) + " / 运行 " + fmtNum(t7) + "（全部任务合计）";
  /* ⑤ 最高缺失率字段 */
  var miss = data.field_missing || {};
  var items = miss.items || [];
  var worst = null;
  items.forEach(function(m){ if(m.rate != null && (!worst || m.rate > worst.rate)) worst = m; });
  $("dq-miss-max").textContent = worst ? worst.rate + "%" : "—";
  $("dq-miss-max-sub").textContent = worst ? worst.label : "字段清单待 TBD-05 拍板";
  /* ② 同步任务健康表 */
  $("tb-dq-sync").innerHTML = sync.map(function(j){
    var st = j.last_status;
    return '<tr>'
      + '<td>' + esc(j.name) + '<div class="cell-sub">' + esc(j.job_id) + '</div></td>'
      + '<td><div class="cell-sub">' + esc(j.trigger) + '</div>' + esc(j.schedule) + '</td>'
      + '<td>' + fmtTime(j.last_run_time) + '</td>'
      + '<td>' + dqStatusTag(st) + '</td>'
      + '<td>' + fmtTime(j.last_success_time) + '</td>'
      + '<td>' + fmtNum(j.success_7d || 0) + ' / ' + fmtNum(j.total_7d || 0) + ' / ' + fmtNum(j.fail_7d || 0) + '</td>'
      + '<td>' + (j.success_rate_7d != null ? j.success_rate_7d + "%" : '<span class="cell-sub">—</span>') + '</td>'
      + '</tr>';
  }).join("") || '<tr><td colspan="7"><div class="empty">暂无数据</div></td></tr>';
  /* ③ 快照覆盖明细（复用 dash-task-line 左右布局） */
  var covLines = '<div class="dash-task-line"><span class="tk-label">最早固化日</span><span class="tk-val">' + (cov.first_date || "—") + '</span></div>'
    + '<div class="dash-task-line"><span class="tk-label">最新固化日</span><span class="tk-val">' + (cov.latest_date || "—") + '</span></div>'
    + '<div class="dash-task-line"><span class="tk-label">已固化 / 应覆盖</span><span class="tk-val">' + cov.days_covered + " / " + cov.expected_days + ' 天</span></div>'
    + '<div class="dash-task-line"><span class="tk-label">缺失天数</span><span class="tk-val">'
    + ((cov.missing_total || 0) > 0 ? '<span class="tag warning">缺 ' + cov.missing_total + ' 天</span>' : '<span class="tag success">无缺失</span>')
    + '</span></div>';
  if((cov.missing_total || 0) > 0 && (cov.missing_dates || []).length){
    covLines += '<div class="cell-sub" style="margin-top:6px;line-height:1.8">缺失：' + esc(cov.missing_dates.join("、"))
      + ((cov.missing_total || 0) > cov.missing_dates.length ? " 等" : "") + '</div>';
  }
  $("dq-cov").innerHTML = covLines;
  /* ④ 全量任务完成度 */
  $("tb-dq-full").innerHTML = (data.full_tasks || []).map(function(t){
    return '<tr>'
      + '<td>' + esc(t.label) + '<div class="cell-sub">' + esc(t.task_type) + (t.task_id != null ? ' · #' + t.task_id : "") + '</div></td>'
      + '<td>' + fmtTime(t.start_time) + '</td>'
      + '<td>' + dqStatusTag(t.status) + '</td>'
      + '<td>' + (t.task_id != null ? (fmtNum(t.success || 0) + ' / ' + fmtNum(t.fail || 0) + ' / ' + fmtNum(t.total || 0)) : '<span class="cell-sub">从未运行</span>') + '</td>'
      + '</tr>';
  }).join("") || '<tr><td colspan="4"><div class="empty">暂无数据</div></td></tr>';
  /* ⑤ 关键字段缺失率表 */
  $("dq-miss-note").textContent = miss.note || "字段清单待 TBD-05 拍板";
  $("tb-dq-miss").innerHTML = items.map(function(m){
    return '<tr>'
      + '<td>' + esc(m.label) + '</td>'
      + '<td>' + fmtNum(m.missing || 0) + '</td>'
      + '<td>' + fmtNum(m.total || 0) + '</td>'
      + '<td>' + (m.rate != null ? (m.rate >= 30 ? '<span class="tag danger">' + m.rate + '%</span>' : (m.rate >= 10 ? '<span class="tag warning">' + m.rate + '%</span>' : m.rate + '%')) : '<span class="cell-sub">—</span>') + '</td>'
      + '</tr>';
  }).join("") || '<tr><td colspan="4"><div class="empty">暂无数据</div></td></tr>';
}
$("btn-dq-refresh").onclick = function(){ loadDataQuality(); };


/* D1 方案二：一级模块点击已并入手风琴侧栏 sn-hd（renderSidenav 内绑定） */
/* 首页置顶：独立首页项点击（默认登录落地页） */
var snHomeEl = $("sn-home");
if(snHomeEl) snHomeEl.onclick = function(){ openTab("dashboard"); };

/* ================================================================
   页面⓪：客户列表（W4，行级过滤由后端 SQL 层注入，前端原样展示）
   ================================================================ */
var custPage = 1, custTotalPages = 1, custPageSize = 10;   /* D3-2：每页条数可选（默认 10 保持原行为） */
var custFilterLoaded = false;

/* 添加来源展示映射（企微 add_way 枚举，联调待固化；未知值回退原始码） */
var ADD_WAY_LABEL = {1:"扫码添加",2:"搜索手机号添加",3:"名片分享",4:"从群聊添加",5:"手机通讯录",6:"管理员分配"};
var FOLLOW_STATE_LABEL = {0:"正常",1:"待继承",2:"已继承",3:"已离任"};
var TYPE_LABEL = {1:"微信用户",2:"企业微信用户"};
var GENDER_LABEL = {0:"未知",1:"男",2:"女"};

function addWayLabel(v){ return v == null ? "—" : (ADD_WAY_LABEL[v] || ("来源 " + v)); }
function stateLabel(v){ return v == null ? "—" : (FOLLOW_STATE_LABEL[v] || ("状态 " + v)); }
function maskEuid(eid){
  if(!eid) return "—";
  return eid.length > 12 ? eid.slice(0, 4) + "****" + eid.slice(-4) : eid;
}

/* 筛选下拉选项（跟进成员/门店，取自可见域内的数据） */
async function loadCustFilterOptions(){
  if(custFilterLoaded) return;
  custFilterLoaded = true;
  try{
    var data = await api("GET", SYNC_API + "/members?page=1&page_size=100&status=1");
    var sel = $("cust-follow");
    (data.items || []).forEach(function(m){
      var op = document.createElement("option");
      op.value = m.wecom_userid;
      op.textContent = (m.name || m.wecom_userid) + "（" + m.wecom_userid + "）";
      sel.appendChild(op);
    });
  }catch(e){ /* 筛选选项加载失败不阻塞列表 */ }
  try{
    var data2 = await api("GET", SYNC_API + "/departments/store-mapping");
    var sel2 = $("cust-store");
    (data2.items || []).filter(function(d){ return d.is_store; }).forEach(function(d){
      var op = document.createElement("option");
      op.value = d.id;
      op.textContent = d.store_name || d.name;
      sel2.appendChild(op);
    });
  }catch(e){ /* 同上 */ }
  // W5：标签筛选选择器（拉取企业标签库；无权限/未同步时保持空选项）
  try{
    var data3 = await api("GET", TAG_API + "?page=1&page_size=200&tag_type=1");
    var sel3 = $("cust-tag");
    (data3.items || []).forEach(function(t){
      var op = document.createElement("option");
      op.value = t.tag_id;
      op.textContent = t.group_name ? t.tag_name + "（" + t.group_name + "）" : t.tag_name;
      sel3.appendChild(op);
    });
  }catch(e){ /* 标签库未同步/无权限不阻塞列表筛选 */ }
}

function canMark(){
  return !!(ME && ME.perms && ME.perms.indexOf("wecom:customer:mark") >= 0);
}

async function loadCustomers(p){
  if(p !== undefined) custPage = p;
  var seq = listSeq("cust");                 // 本次请求序号：过期响应丢弃
  setTableLoading("tb-cust", true);         // 立即给出加载反馈
  $("cust-prev").disabled = true; $("cust-next").disabled = true;   // 加载期间禁用翻页，防连点
  var url = CUST_API + "?page=" + custPage + "&page_size=" + custPageSize;
  var kw = $("cust-kw").value.trim();
  if(kw) url += "&keyword=" + encodeURIComponent(kw);
  var fu = $("cust-follow").value;
  if(fu) url += "&follow_userid=" + encodeURIComponent(fu);
  var st = $("cust-store").value;
  if(st) url += "&store_dept_id=" + st;
  var tg = $("cust-tag").value;
  if(tg) url += "&tag_id=" + encodeURIComponent(tg);
  var fs = $("cust-state").value;
  if(fs !== "") url += "&follow_state=" + encodeURIComponent(fs);
  var aw = $("cust-addway").value;
  if(aw !== "") url += "&add_way=" + aw;
  var d1 = $("cust-date-start").value;
  if(d1) url += "&add_time_start=" + d1;
  var d2 = $("cust-date-end").value;
  if(d2) url += "&add_time_end=" + d2;
  try{
    var data = await api("GET", url);
    if(listStale("cust", seq)) return;      // 期间用户又翻了页/改了查询，本次结果作废
    custTotalPages = Math.max(1, Math.ceil(data.total / custPageSize));
    if(custPage > custTotalPages){ custPage = custTotalPages; return loadCustomers(); }
    $("cust-total").textContent = "共 " + data.total + " 条";
    $("cust-cur").textContent = custPage + " / " + custTotalPages;
    $("cust-prev").disabled = custPage <= 1;
    $("cust-next").disabled = custPage >= custTotalPages;
    window.__custRows = data.items || [];
    var tb = $("tb-cust");
    if(!window.__custRows.length){
      tb.innerHTML = '<tr><td colspan="14"><div class="empty">暂无客户数据——请在「同步任务管理」触发客户同步（需已配置自建应用 Secret，并已加入客户联系可调用应用）</div></td></tr>';
      return;
    }
    tb.innerHTML = window.__custRows.map(function(c, i){
      // 企业标签：企业标签库里的名称。st 开头是规则组标签，不放在这一列。
      var entList = (c.tags || []).filter(function(t){
        return String(t.tag_id || "").indexOf("st") !== 0;
      });
      var entTitle = entList.map(function(t){ return t.tag_name || t.tag_id; }).join("、");
      var entTags = entList.map(function(t){
        return '<span class="tag neutral">' + esc(t.tag_name || t.tag_id) + "</span>";
      }).join("");
      var tags = tagNameCount(entTags, entTitle, entList.length);
      // 规则组标签名称全部放进格子里横向滚动，行高保持 40px，不把表格撑开。名称后面是个数。
      var ruleTitle = (c.rule_tags || []).map(function(t){ return t.tag_name; }).join("、");
      var ruleTags = (c.rule_tags || []).map(function(t){
        return '<span class="tag primary">' + esc(t.tag_name) + "</span>";
      }).join("");
      var ruleCell = tagNameCount(ruleTags, ruleTitle, (c.rule_tags || []).length);
      // 个人标签（92114 type=2 落库缓存，W43）：标签名前带分组名，去重按 分组+名称。
      var pList = (c.personal_tags || []).map(function(t){
        return (t.group_name ? t.group_name + "·" : "") + t.tag_name;
      });
      var pTitle = pList.join("、");
      var pTags = (c.personal_tags || []).map(function(t){
        return '<span class="tag success">' + esc((t.group_name ? t.group_name + "·" : "") + t.tag_name) + "</span>";
      }).join("");
      var pCell = tagNameCount(pTags, pTitle, (c.personal_tags || []).length);
      // 跟进人数标识：仅 ≥2 人（多人跟进）显示橙色「N 人跟进」，1 人只显示名字不显示标识；计数=本行展示的有效跟进成员数（非 admin 已按可见域裁剪）
      var fn = (c.follows || []).length;
      var follows = fn
        ? (fn > 1 ? '<span class="tag mini warning">' + fn + " 人跟进</span> " : "")
          + c.follows.map(function(f){ return esc(f.member_name || f.wecom_userid); }).join("、")
        : "—";
      var stores = c.store_names.length ? esc(c.store_names.join("、")) : "—";
      var state = c.follows.length
        ? stateLabel(c.follows[0].follow_state) : "—";
      var ops = "<button class='tbtn' data-cdetail='" + i + "'>详情</button>";
      if(canMark()){
        ops += " <button class='tbtn' data-cmark='" + i + "'>打标签</button>"
             + " <button class='tbtn' data-cremark='" + i + "'>备注</button>";
      }
      return "<tr>"
        + "<td><input type='checkbox' data-csel='" + i + "'" + (custSel[c.external_userid] ? " checked" : "") + "></td>"
        + "<td><div style='display:flex;align-items:center;gap:8px'>"
        +   "<span class='avatar' style='width:28px;height:28px;font-size:13px'>" + esc((c.name || "?").charAt(0)) + "</span>"
        +   "<span class='cell-main'>" + esc(c.name || "未设置昵称") + "</span></div></td>"
        + "<td title=\"" + esc(c.external_userid) + "\">" + esc(maskEuid(c.external_userid)) + "</td>"
      + "<td>" + tags + "</td>"
      + "<td>" + follows + "</td>"
      + "<td style='max-width:140px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap' title=\"" + esc(c.wecom_remark || "") + "\">" + (c.wecom_remark ? esc(c.wecom_remark) : "<span class='cell-sub'>—</span>") + "</td>"
      + "<td>" + ruleCell + "</td>"
      + "<td>" + pCell + "</td>"
      + "<td>" + stores + "</td>"
        + "<td>" + state + "</td>"
        + "<td>" + addWayLabel(c.add_way) + "</td>"
        + "<td>" + fmtTime(c.add_time) + "</td>"
        + "<td>" + fmtTime(c.sync_time) + "</td>"
        + "<td>" + ops + "</td>"
        + "</tr>";
    }).join("");
    Array.prototype.forEach.call(tb.querySelectorAll("[data-cdetail]"), function(b){
      b.onclick = function(){ openCustDetail(window.__custRows[parseInt(b.dataset.cdetail, 10)].external_userid); };
    });
    Array.prototype.forEach.call(tb.querySelectorAll("[data-cmark]"), function(b){
      b.onclick = function(){ openTagMarkModal(window.__custRows[parseInt(b.dataset.cmark, 10)].external_userid); };
    });
    Array.prototype.forEach.call(tb.querySelectorAll("[data-cremark]"), function(b){
      b.onclick = function(){ openRemarkModal(window.__custRows[parseInt(b.dataset.cremark, 10)].external_userid); };
    });
    /* D3-2 批量选择：行勾选 / 表头全选状态联动 */
    Array.prototype.forEach.call(tb.querySelectorAll("[data-csel]"), function(cb){
      cb.onchange = function(){
        var r = window.__custRows[parseInt(cb.dataset.csel, 10)];
        bulkToggleRow(custSel, r, "external_userid", cb.checked);
        bulkSync("cust", custSel, window.__custRows, "external_userid");
      };
    });
    bulkSync("cust", custSel, window.__custRows, "external_userid");
  }catch(e){
    if(listStale("cust", seq)) return;
    $("tb-cust").innerHTML = '<tr><td colspan="14"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }finally{
    if(!listStale("cust", seq)) setTableLoading("tb-cust", false);   // 仅最新请求负责收起遮罩
  }
}

$("btn-cust-search").onclick = function(){ custPage = 1; loadCustomers(); };
/* 按月筛选：选中月份自动填充起止日期并触发客户查询 */
buildMonthOptions($("cust-month"));
$("cust-month").onchange = function(){ applyMonthRange(this.value, "cust-date-start", "cust-date-end", false); if(this.value){ custPage = 1; loadCustomers(); } };
$("cust-kw").addEventListener("keydown", function(e){ if(e.key === "Enter"){ custPage = 1; loadCustomers(); } });
$("btn-cust-reset").onclick = function(){
  $("cust-kw").value = ""; $("cust-follow").value = ""; $("cust-store").value = "";
  $("cust-tag").value = ""; $("cust-state").value = ""; $("cust-addway").value = "";
  $("cust-date-start").value = ""; $("cust-date-end").value = ""; $("cust-month").value = "";
  custPage = 1; loadCustomers(); showMsg("筛选条件已重置");
};
$("cust-prev").onclick = function(){ if(custPage > 1){ custPage--; loadCustomers(); } };
$("cust-next").onclick = function(){ if(custPage < custTotalPages){ custPage++; loadCustomers(); } };
$("btn-cust-refresh").onclick = function(){ loadCustomers(); };

/* ==================== D3 批次 2：列表页增强（02 §3.2） ==================== */
var custSel = {};    // external_userid -> 行快照（跨页保留）
var groupSel = {};   // chat_id -> 行快照

function bulkToggleRow(selMap, row, key, checked){
  if(!row) return;
  if(checked) selMap[row[key]] = row; else delete selMap[row[key]];
}
/* 插入式批量条：勾选任意行即出现，清空即消失；表头全选按「本页」计算 checked/indeterminate */
function bulkSync(prefix, selMap, rows, key){
  var n = Object.keys(selMap).length;
  var cnt = $(prefix + "-sel-count"), bar = $(prefix + "-bulkbar"), all = $(prefix + "-sel-all");
  if(cnt) cnt.textContent = n;
  if(bar) bar.classList.toggle("show", n > 0);
  if(all){
    var onPage = rows.filter(function(r){ return selMap[r[key]]; }).length;
    all.checked = rows.length > 0 && onPage === rows.length;
    all.indeterminate = onPage > 0 && onPage < rows.length;
  }
}
function bulkClear(selMap, prefix, tbodyId){
  Object.keys(selMap).forEach(function(k){ delete selMap[k]; });
  Array.prototype.forEach.call($(tbodyId).querySelectorAll("input[type=checkbox]"), function(cb){ cb.checked = false; });
  bulkSync(prefix, selMap, [], "");
}
function bulkExportSel(selMap, filename, headers, pick){
  var keys = Object.keys(selMap);
  if(!keys.length){ showMsg("请先勾选要导出的行", "error"); return; }
  _downloadCsv(filename, headers, keys.map(function(k){ return pick(selMap[k]); }));
  showMsg("已导出 " + keys.length + " 条所选记录");
}
function _csvDateTag(){ return new Date().toISOString().slice(0, 19).replace(/[T:]/g, ""); }
/* 列表加载态（12-01 客户列表翻页/查询无反馈修复）：
   - setTableLoading：请求期间在表格上盖遮罩 + 转圈「加载中…」
   - listSeq/listStale：请求序号，快速连点翻页/查询时丢弃过期响应，避免旧结果覆盖新页 */
function setTableLoading(tbodyId, on){
  var tb = $(tbodyId); if(!tb) return;
  var wrap = tb.closest ? tb.closest(".tbl-wrap") : null; if(!wrap) return;
  var ov = wrap.querySelector(".tbl-loading");
  if(on){
    if(!ov){
      ov = document.createElement("div");
      ov.className = "tbl-loading";
      ov.innerHTML = '<span class="spin"></span>加载中…';
      wrap.appendChild(ov);
    }
  }else if(ov){ ov.remove(); }
}
var __listSeq = {};
function listSeq(key){ __listSeq[key] = (__listSeq[key] || 0) + 1; return __listSeq[key]; }
function listStale(key, seq){ return seq !== __listSeq[key]; }

/* 表脚分页增强：每页条数（10/20/50/100，后端上限 100）+ 跳页（回车，越界提示不跳转） */
function enhancePager(prefix, o){
  var sel = $(prefix + "-size"), jump = $(prefix + "-jump");
  if(!sel || !jump) return;
  sel.value = String(o.getSize());
  sel.onchange = function(){ o.setSize(parseInt(sel.value, 10) || 10); o.setPage(1); o.reload(); };
  jump.onkeydown = function(e){
    if(e.key !== "Enter") return;
    var n = parseInt(jump.value, 10), pages = o.getPages();
    if(!n || n < 1 || n > pages){ showMsg("页码超出范围（1~" + pages + "）", "error"); return; }
    o.setPage(n); jump.value = ""; o.reload();
  };
}
/* 注意：三个 enhancePager(...) 调用不能放在这里——oper-detail 的 getSize 依赖
   operDetail（第 6908 行才赋值），顶层提前执行会 TypeError 中断整个脚本加载
   （12-01 重启后菜单全消失的根因）。已移至 operDetail 定义之后。 */
/* 表头全选（本页） */
$("cust-sel-all").onchange = function(){
  var chk = this;
  (window.__custRows || []).forEach(function(r){ bulkToggleRow(custSel, r, "external_userid", chk.checked); });
  Array.prototype.forEach.call($("tb-cust").querySelectorAll("[data-csel]"), function(cb){ cb.checked = chk.checked; });
  bulkSync("cust", custSel, window.__custRows || [], "external_userid");
};
$("group-sel-all").onchange = function(){
  var chk = this;
  (window.__groupRows || []).forEach(function(r){ bulkToggleRow(groupSel, r, "chat_id", chk.checked); });
  Array.prototype.forEach.call($("tb-group").querySelectorAll("[data-gsel]"), function(cb){ cb.checked = chk.checked; });
  bulkSync("group", groupSel, window.__groupRows || [], "chat_id");
};
$("btn-cust-clear-sel").onclick = function(){ bulkClear(custSel, "cust", "tb-cust"); };
$("btn-group-clear-sel").onclick = function(){ bulkClear(groupSel, "group", "tb-group"); };
/* 标签名称在前，个数固定在格子右侧，不跟名称一起被横向滚走 */
function tagNameCount(chipsHtml, title, count){
  var body = chipsHtml
    ? '<div class="rule-tag-cell" title="' + esc(title) + '">' + chipsHtml + "</div>"
    : '<span class="cell-sub">—</span>';
  return '<div class="tag-name-count">' + body + '<span class="tag-count">' + count + "</span></div>";
}
/* 客户导出共用口径（12-03）：列头与取值同「导出所选」，筛选导出复用 */
var CUST_EXPORT_HEADERS = ["客户", "external_userid", "企业标签", "跟进成员", "企微备注", "规则组标签", "个人标签", "所属门店", "跟进状态", "添加来源", "添加时间", "最近同步"];
function custExportPick(c){
  var entList = (c.tags || []).filter(function(t){
    return String(t.tag_id || "").indexOf("st") !== 0;
  });
  var entNames = entList.map(function(t){ return t.tag_name || t.tag_id; }).join("；");
  var ruleNames = (c.rule_tags || []).map(function(t){ return t.tag_name; });
  var personalNames = (c.personal_tags || []).map(function(t){
    return (t.group_name ? t.group_name + "·" : "") + t.tag_name;
  });
  return [c.name || "未设置昵称", maskEuid(c.external_userid),
    (entNames || "—") + "（" + entList.length + "）",
    (c.follows || []).map(function(f){ return f.member_name || f.wecom_userid; }).join("、"),
    c.wecom_remark || "—",
    (ruleNames.join("；") || "—") + "（" + ruleNames.length + "）",
    (personalNames.join("；") || "—") + "（" + personalNames.length + "）",
    (c.store_names || []).join("、"),
    (c.follows && c.follows.length) ? stateLabel(c.follows[0].follow_state) : "—",
    addWayLabel(c.add_way), fmtTime(c.add_time), fmtTime(c.sync_time)];
}
/* 按当前筛选条件构造查询串（与 loadCustomers 参数完全一致，不含分页） */
function custFilterQuery(){
  var q = "";
  var kw = $("cust-kw").value.trim();
  if(kw) q += "&keyword=" + encodeURIComponent(kw);
  var fu = $("cust-follow").value;
  if(fu) q += "&follow_userid=" + encodeURIComponent(fu);
  var st = $("cust-store").value;
  if(st) q += "&store_dept_id=" + st;
  var tg = $("cust-tag").value;
  if(tg) q += "&tag_id=" + encodeURIComponent(tg);
  var fs = $("cust-state").value;
  if(fs !== "") q += "&follow_state=" + encodeURIComponent(fs);
  var aw = $("cust-addway").value;
  if(aw !== "") q += "&add_way=" + aw;
  var d1 = $("cust-date-start").value;
  if(d1) q += "&add_time_start=" + d1;
  var d2 = $("cust-date-end").value;
  if(d2) q += "&add_time_end=" + d2;
  return q;
}
/* 按当前筛选导出全量（12-03）：循环分页拉取（后端单页上限 100），大结果集先确认 */
$("btn-cust-export-filter").onclick = async function(){
  var btn = this;
  btn.disabled = true;
  showMsg("正在导出客户列表…");
  try{
    var q = custFilterQuery();
    var first = await api("GET", CUST_API + "?page=1&page_size=100" + q);
    var total = first.total || 0;
    if(!total){ showMsg("当前筛选条件下无可导出的客户", "error"); return; }
    if(total > 20000 && !confirm("当前筛选共 " + total + " 条客户，导出可能耗时较长且生成较大文件，是否继续？")) return;
    var all = first.items || [];
    var pages = Math.ceil(total / 100);
    for(var p = 2; p <= pages; p++){
      var d = await api("GET", CUST_API + "?page=" + p + "&page_size=100" + q);
      all = all.concat(d.items || []);
      if(p % 20 === 0) showMsg("正在导出客户列表… " + all.length + " / " + total);
    }
    _downloadCsv("客户_筛选结果_" + _csvDateTag() + ".csv", CUST_EXPORT_HEADERS, all.map(custExportPick));
    showMsg("已导出 " + all.length + " 条客户（共 " + total + " 条）");
  }catch(e){
    showMsg("导出失败：" + e.message, "error");
  }finally{
    btn.disabled = false;
  }
};
/* 批量导出所选（前端 CSV，脱敏口径与列表展示一致；后端无批量端点，不做摆设按钮） */
$("btn-cust-export-sel").onclick = function(){
  bulkExportSel(custSel, "客户_所选_" + _csvDateTag() + ".csv", CUST_EXPORT_HEADERS, custExportPick);
};
$("btn-group-export-sel").onclick = function(){
  bulkExportSel(groupSel, "客户群_所选_" + _csvDateTag() + ".csv",
    ["群名称", "chat_id", "群主", "所属门店", "成员数", "建群时间", "状态", "最近同步"],
    function(g){
      return [g.name || "（未命名群）", maskEuid(g.chat_id), g.owner_name || g.owner,
        g.store_name || "—", g.member_count, fmtTime(g.create_time),
        g.status === 1 ? "正常" : (g.status === 0 ? "已解散" : String(g.status)), fmtTime(g.sync_time)];
    });
};

/* ---------- 客户详情弹窗 ---------- */
var custDetailData = null;

async function openCustDetail(external_userid){
  try{
    var d = await api("GET", CUST_API + "/" + encodeURIComponent(external_userid));
    custDetailData = d;
    renderCustDetail(d);
    openModal("m-custdetail");
  }catch(e){
    showMsg("客户详情加载失败：" + e.message, "error");
  }
}

function canViewSensitive(){
  return !!(ME && ME.perms && ME.perms.indexOf("wecom:customer:viewSensitive") >= 0);
}

function renderCustDetail(d){
  var body = $("cust-detail-body");
  var tagName = function(t){ return esc(t.tag_name || t.tag_id); };
  /* 3.3 状态标签移到抽屉头部，避免头部与内容区重复表达 */
  var stTag = $("cust-detail-status");
  if(stTag){
    var lost = d.status === 0;
    stTag.className = "tag " + (lost ? "danger" : "success");
    stTag.textContent = lost ? "已流失" : "正常";
  }
  var tags = d.tags && d.tags.length
    ? d.tags.map(function(t){ return '<span class="tag primary">' + tagName(t) + "</span>"; }).join(" ")
    : '<span class="cell-sub">暂无标签</span>';
  var ruleSeen = {};
  var personalNames = [];
  var personalSeen = {};
  var ruleNames = [];
  (d.follows || []).forEach(function(f){
    (f.live_tags || []).forEach(function(t){
      if(!t.tag_name) return;
      if(Number(t.tag_type) === 2){
        var pkey = (t.group_name || "") + "|" + t.tag_name;
        if(!personalSeen[pkey]){
          personalSeen[pkey] = true;
          personalNames.push((t.group_name ? t.group_name + "·" : "") + t.tag_name);
        }
        return;
      }
      if(!ruleSeen[t.tag_name]){
        ruleSeen[t.tag_name] = true;
        ruleNames.push(t.tag_name);
      }
    });
  });
  var ruleTags = ruleNames.length
    ? '<div class="rule-tag-wrap" title="' + esc(ruleNames.join("、")) + '">'
      + ruleNames.map(function(n){ return '<span class="tag primary">' + esc(n) + "</span>"; }).join("")
      + "</div>"
    : "—";
  var personalTags = personalNames.length
    ? '<div class="rule-tag-wrap" title="' + esc(personalNames.join("、")) + '">'
      + personalNames.map(function(n){ return '<span class="tag success">' + esc(n) + "</span>"; }).join("")
      + "</div>"
    : "—";
  var hd = '<div class="dhd" style="display:flex;align-items:center;gap:10px">'
    + "<span class='avatar' style='width:44px;height:44px;font-size:18px'>" + esc((d.name || "?").charAt(0)) + "</span>"
    + "<div><div class='dname' style='font-size:15px;font-weight:600'>" + esc(d.name || "未设置昵称")
    +   " <span class='tag primary' style='margin-left:6px;vertical-align:2px'>" + (TYPE_LABEL[d.type] || "外部联系人") + "</span>"
    + "</div>"
    + "<div style='margin-top:6px;display:flex;flex-wrap:wrap;gap:6px'>" + tags + "</div></div>"
    + "<span style='margin-left:auto'></span>"
    + (canMark()
        ? " <button class='tbtn' id='btn-detail-mtag'>编辑标签</button><button class='tbtn' id='btn-detail-remark'>编辑备注</button>"
        : "")
    + "</div>";
  var unionidCell = "<span id='cust-unionid-val'>" + esc(d.unionid_masked || "—") + "</span>";
  if(canViewSensitive() && d.unionid_masked){
    unionidCell += " <button class='tbtn' id='btn-reveal-unionid'>查看明文</button>"
      + "<div class='tip' style='margin-top:4px'>明文查看将记录审计日志</div>";
  }
  var grid = '<div class="info-grid" style="display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-top:14px">'
    + "<div><div class='tip'>external_userid</div><div style='font-size:13px;word-break:break-all'>" + esc(d.external_userid) + "</div></div>"
    + "<div><div class='tip'>unionid</div><div style='font-size:13px'>" + unionidCell + "</div></div>"
    + "<div><div class='tip'>性别</div><div style='font-size:13px'>" + (GENDER_LABEL[d.gender] || "未知") + "</div></div>"
    + "<div><div class='tip'>添加来源</div><div style='font-size:13px'>" + addWayLabel(d.add_way) + "</div></div>"
    + "<div><div class='tip'>添加时间</div><div style='font-size:13px'>" + fmtTime(d.add_time) + "</div></div>"
    + "<div><div class='tip'>所属门店</div><div style='font-size:13px'>" + (d.store_names.length ? esc(d.store_names.join("、")) : "—") + "</div></div>"
    + "<div><div class='tip'>企业全称</div><div style='font-size:13px'>" + esc(d.corp_full_name || d.corp_name || "—") + "</div></div>"
    + "<div><div class='tip'>本地备注</div><div style='font-size:13px'>" + esc(d.local_remark || "—") + "</div></div>"
    + "<div><div class='tip'>最近同步</div><div style='font-size:13px'>" + fmtTime(d.sync_time) + "</div></div>"
    + "<div><div class='tip'>规则组标签</div><div style='font-size:13px'>" + ruleTags + "</div></div>"
    + "<div><div class='tip'>个人标签</div><div style='font-size:13px'>" + personalTags + "</div></div>"
    + "</div>";
  var followList = d.follows || [];
  var buildFollowRow = function(f){
    var ftags = (f.tags && f.tags.length)
      ? f.tags.map(function(t){ return '<span class="tag neutral mini">' + tagName(t) + "</span>"; }).join(" ")
      : "";
    /* 客户标签名称：92114 落库缓存。type=3 规则组蓝色只显示标签名；type=2 个人绿色显示 分组·标签名 */
    var liveTags = (f.live_tags && f.live_tags.length)
      ? f.live_tags.map(function(t){
          if(Number(t.tag_type) === 2){
            return '<span class="tag mini success" title="个人标签' + (t.group_name ? "·" + esc(t.group_name) : "") + '">'
              + esc((t.group_name ? t.group_name + "·" : "") + t.tag_name) + "</span>";
          }
          return '<span class="tag mini primary" title="规则组标签">' + esc(t.tag_name) + "</span>";
        }).join(" ")
      : "";
    var ftagsAll = (ftags || liveTags)
      ? '<div class="rule-tag-cell">' + ftags + (ftags && liveTags ? " " : "") + liveTags + "</div>"
      : "—";
    return "<tr>"
      + "<td>" + esc(f.member_name || f.wecom_userid) + "（" + esc(f.wecom_userid) + "）</td>"
      + "<td>" + esc(f.wecom_remark || "—") + "</td>"
      + "<td>" + stateLabel(f.follow_state) + "</td>"
      + "<td>" + addWayLabel(f.add_way) + "</td>"
      + "<td>" + fmtTime(f.add_time) + "</td>"
      + "<td>" + ftagsAll + "</td>"
      + "</tr>";
  };
  var emptyFollow = '<tr><td colspan="6"><div class="empty">暂无跟进成员</div></td></tr>';
  var allFollowRows = followList.map(buildFollowRow).join("") || emptyFollow;
  /* 3.3 关联数据区：最多 5 行，超出给「查看全部」就地展开（抽屉不做内部分页、无独立页签可跳） */
  var shownFollowRows = followList.slice(0, 5).map(buildFollowRow).join("") || emptyFollow;
  var panes = '<div style="margin-top:16px"><div class="tip" style="margin-bottom:6px">跟进成员（' + followList.length + "）</div>"
    + "<table class='minitbl'><thead><tr><th>跟进成员</th><th>企微备注</th><th>跟进状态</th><th>添加来源</th><th>添加时间</th><th>标签</th></tr></thead>"
    + "<tbody id='cust-detail-follows'>" + shownFollowRows + "</tbody></table>"
    + (followList.length > 5 ? '<div style="margin-top:8px"><button class="tbtn" id="btn-detail-follows-all">查看全部 ' + followList.length + " 条</button></div>" : "")
    + "</div>"
    + '<div class="tip" style="margin-top:12px">跟进成员行里，灰色标签来自企业标签库；蓝色标签是规则组标签名称（只显示标签名，不显示规则组名）；绿色标签是跟进成员打的个人标签（显示 分组名·标签名。打开详情时读落库缓存，过期后从客户详情接口刷新，拉取失败时不展示）。</div>';
  body.innerHTML = hd + grid + panes;
  var allFollowBtn = $("btn-detail-follows-all");
  if(allFollowBtn) allFollowBtn.onclick = function(){
    $("cust-detail-follows").innerHTML = allFollowRows;
    allFollowBtn.remove();
  };
  var revealBtn = $("btn-reveal-unionid");
  if(revealBtn){
    revealBtn.onclick = async function(){
      try{
        var r = await api("POST", CUST_API + "/" + encodeURIComponent(d.external_userid) + "/reveal-unionid", {});
        $("cust-unionid-val").textContent = r.unionid || "—";
        revealBtn.remove();
        showMsg("已查看明文（本次操作已记录审计日志）");
      }catch(e){
        showMsg("明文查看失败：" + e.message, "error");
      }
    };
  }
  var mtagBtn = $("btn-detail-mtag");
  if(mtagBtn){
    mtagBtn.onclick = function(){ closeModal("m-custdetail"); openTagMarkModal(d.external_userid); };
  }
  var mremarkBtn = $("btn-detail-remark");
  if(mremarkBtn){
    mremarkBtn.onclick = function(){ closeModal("m-custdetail"); openRemarkModal(d.external_userid); };
  }
}

/* ================================================================
   页面⓪b：企业标签库（W5，分组表格 + 同步/新建/删除）
   ================================================================ */
var TAG_TYPE_LABEL = {1: "企业标签", 2: "个人标签", 3: "规则组标签"};
var taglibItems = [];

function csvSafe(value){
  var s = value == null ? "" : String(value);
  return /^[=+\-@]/.test(s) ? "'" + s : s;
}
function taglibStoreId(){
  var sel = $("taglib-store");
  return sel && sel.value ? sel.value : "";
}
var taglibCache = null;
function taglibScopeKey(){
  return taglibStoreId() + "|" + ($("taglib-status") ? $("taglib-status").value : "");
}
function taglibScopeQuery(){
  var q = "&with_usage=1";
  var st = $("taglib-status").value;
  if(st !== "") q += "&status=" + st;
  var store = taglibStoreId();
  if(store) q += "&store_dept_id=" + encodeURIComponent(store);
  return q;
}
function taglibKeyword(){
  return $("taglib-kw").value.trim().toLowerCase();
}
function taglibMatchKeyword(t, kw){
  if(!kw) return true;
  return String(t.tag_name || "").toLowerCase().indexOf(kw) >= 0
    || String(t.group_name || "").toLowerCase().indexOf(kw) >= 0
    || String(t.tag_id || "").toLowerCase().indexOf(kw) >= 0;
}
function taglibVisibleItems(items){
  var kw = taglibKeyword();
  var list = items || [];
  if(taglibStoreId()) list = list.filter(function(t){ return tagCustomerCnt(t) > 0; });
  if(!kw) return list;
  return list.filter(function(t){ return taglibMatchKeyword(t, kw); });
}
function taglibRuleItems(data){
  if($("taglib-status") && $("taglib-status").value === "0") return [];
  return taglibVisibleItems((data && data.rule_tags) || []);
}
function taglibPct(t){
  return (t.pct == null ? 0 : t.pct) + "%";
}
async function fetchAllCorpTags(extra){
  var all = [], page = 1, total = 0;
  var summary = {
    total_customers: 0, tagged_customers: 0, untagged_customers: 0,
    coverage_rate: 0, orphans: [], orphan_cnt: 0
  };
  while(page <= 50){
    var data = await api("GET", TAG_API + "?page=" + page + "&page_size=500" + (extra || ""));
    if(page === 1){
      summary = {
        total_customers: data.total_customers || 0,
        tagged_customers: data.tagged_customers || 0,
        untagged_customers: data.untagged_customers || 0,
        coverage_rate: data.coverage_rate || 0,
        orphans: data.orphans || [],
        orphan_cnt: data.orphan_cnt || 0,
        rule_tags: data.rule_tags || []
      };
    }
    total = data.total || 0;
    var items = data.items || [];
    all = all.concat(items);
    if(!items.length || all.length >= total) break;
    page++;
  }
  summary.total = total;
  summary.items = all;
  return summary;
}
function tagCustomerCnt(t){ return t && t.customer_cnt ? t.customer_cnt : 0; }
function groupCorpTags(items){
  var map = {}, order = [];
  (items || []).forEach(function(t){
    var key = t.group_id || "";
    if(!map[key]){
      map[key] = { id: key, name: t.group_name || "未分组", tags: [] };
      order.push(map[key]);
    }
    map[key].tags.push(t);
  });
  function groupSum(g){
    var n = 0;
    g.tags.forEach(function(t){ n += tagCustomerCnt(t); });
    return n;
  }
  order.sort(function(a, b){
    var d = groupSum(b) - groupSum(a);
    if(d) return d;
    return a.name.localeCompare(b.name, "zh");
  });
  order.forEach(function(g){
    g.tags.sort(function(a, b){
      var d = tagCustomerCnt(b) - tagCustomerCnt(a);
      if(d) return d;
      return String(a.tag_name || "").localeCompare(String(b.tag_name || ""), "zh");
    });
  });
  return order;
}
async function loadTagLibStores(){
  var sel = $("taglib-store");
  if(!sel || sel.dataset.ready === "1") return;
  try{
    var data = await api("GET", TAG_API + "/stores");
    var current = sel.value;
    (data.items || []).forEach(function(s){
      var op = document.createElement("option");
      op.value = String(s.id);
      op.textContent = s.name || ("门店 " + s.id);
      sel.appendChild(op);
    });
    if(current) sel.value = current;
    sel.dataset.ready = "1";
  }catch(e){ /* 门店列表失败时仍可看全部 */ }
}

function canWriteTags(){
  return !!(ME && ME.perms && ME.perms.indexOf("wecom:tag:write") >= 0);
}
function canSync(){
  return !!(ME && ME.perms && ME.perms.indexOf("wecom:sync:trigger") >= 0);
}

/* ---------- 标签分布：与标签库同一次请求，页面上过滤关键字 ---------- */
function paintTagAnalysis(data){
  var corpItems = taglibVisibleItems(data.items);
  var groups = groupCorpTags(corpItems).map(function(g){
    return { group_name: g.name, tag_cnt: g.tags.length, tags: g.tags };
  });
  groups.sort(function(a, b){
    function sum(g){
      var n = 0;
      (g.tags || []).forEach(function(t){ n += tagCustomerCnt(t); });
      return n;
    }
    return sum(b) - sum(a);
  });
  var orphans = (data.orphans || []).filter(function(o){
    return tagCustomerCnt(o) > 0 && taglibMatchKeyword(o, taglibKeyword());
  });
  window.__tagAna = {
    total_customers: data.total_customers || 0,
    tagged_customers: data.tagged_customers || 0,
    coverage_rate: data.coverage_rate || 0,
    orphan_cnt: data.orphan_cnt || 0,
    groups: groups,
    orphans: orphans
  };
  $("tagana-total").textContent = fmtNum(data.total_customers || 0);
  var baseSub = $("tagana-base-sub");
  if(baseSub){
    baseSub.textContent = taglibStoreId()
      ? "当前门店的有效客户（有跟进成员落在这个门店）"
      : "全部有效客户（status=1）";
  }
  $("tagana-tagged").textContent = fmtNum(data.tagged_customers || 0);
  $("tagana-cov").textContent = (data.coverage_rate || 0) + "%";
  var orphanCnt = data.orphan_cnt || 0;
  $("tagana-orphan").textContent = fmtNum(orphanCnt) + (orphanCnt > 0 ? " ⚠" : "");
  var html = groups.map(function(g){
    return g.tags.map(function(t){
      var zero = tagCustomerCnt(t) <= 0;
      return "<tr" + (zero ? " class='tag-row-zero'" : "") + ">"
        + "<td>" + esc(g.group_name) + "</td>"
        + "<td>" + esc(t.tag_name || t.tag_id || "（未命名）") + "</td>"
        + "<td class='num'>" + fmtNum(tagCustomerCnt(t)) + "</td>"
        + "<td class='num'>" + taglibPct(t) + "</td>"
        + "</tr>";
    }).join("");
  }).join("");
  if(orphans.length){
    html += orphans.map(function(o){
      return "<tr>"
        + "<td>孤儿标签（标签库未收录）</td>"
        + "<td><code>" + esc(o.tag_id) + "</code></td>"
        + "<td class='num'>" + fmtNum(o.customer_cnt) + "</td>"
        + "<td class='num'>" + o.pct + "%</td>"
        + "</tr>";
    }).join("");
  }
  $("tb-tagana").innerHTML = html || '<tr><td colspan="4"><div class="empty">暂无打标数据</div></td></tr>';
}
function loadTagAnalysis(){
  taglibCache = null;
  loadTagLib(true);
}
$("btn-tagana-refresh").onclick = function(){ loadTagAnalysis(); };
$("btn-tagana-export").onclick = function(){
  var d = window.__tagAna;
  if(!d){ showMsg("分布还没加载完成", "error"); return; }
  var rows = [];
  (d.groups || []).forEach(function(g){
    (g.tags || []).forEach(function(t){
      rows.push([
        csvSafe(g.group_name), csvSafe(t.tag_name || t.tag_id || ""),
        tagCustomerCnt(t), taglibPct(t)
      ]);
    });
  });
  (d.orphans || []).forEach(function(o){
    rows.push(["孤儿标签（标签库未收录）", csvSafe(o.tag_id), o.customer_cnt, o.pct + "%"]);
  });
  if(!rows.length){ showMsg("没有可导出的分布", "error"); return; }
  _downloadCsv("企业标签分布" + taglibStorePart() + "_" + _csvDateTag() + ".csv",
    ["标签组", "企业标签", "打标客户数", "占基数比"], rows);
  showMsg("已导出企业标签分布 " + rows.length + " 行");
};
function taglibStorePart(){
  var storeOpt = $("taglib-store");
  return storeOpt && storeOpt.value
    ? "_" + String(storeOpt.options[storeOpt.selectedIndex].text || "").replace(/[\\/:*?"<>|]/g, "_").slice(0, 40)
    : "";
}

function taglibDataRows(data){
  var corpItems = taglibVisibleItems(data.items);
  var ruleItems = taglibRuleItems(data);
  var groups = groupCorpTags(corpItems);
  return { corpItems: corpItems, ruleItems: ruleItems, groups: groups };
}
function paintTagLib(data){
  var box = $("taglib-groups");
  var packed = taglibDataRows(data);
  taglibItems = packed.corpItems;
  var ruleItems = packed.ruleItems;
  var groups = packed.groups;
  $("taglib-group-num").textContent = String(groups.length);
  $("taglib-tag-num").textContent = String(taglibItems.length);
  var ruleNum = $("taglib-rule-num");
  if(ruleNum) ruleNum.textContent = String(ruleItems.length);
  $("taglib-base-num").textContent = fmtNum(data.total_customers || 0);
  $("taglib-base-label").textContent = taglibStoreId() ? "名有效客户（当前门店，占比分母）" : "名有效客户（全部，占比分母）";
  paintTagAnalysis(data);
  var rows = [];
  groups.forEach(function(g){
    g.tags.forEach(function(t){
      var zero = tagCustomerCnt(t) <= 0;
      var off = t.status !== 1;
      var del = (!off && canWriteTags() && t.tag_type !== 3)
        ? "<button type='button' class='tag-row-del' data-tdel='" + esc(t.tag_id) + "'>删除</button>"
        : "";
      rows.push("<tr" + (zero ? " class='tag-row-zero'" : "") + ">"
        + "<td>" + esc(g.name) + "</td>"
        + "<td>" + esc(t.tag_name || t.tag_id || "（未命名）") + "</td>"
        + "<td class='num'>" + fmtNum(tagCustomerCnt(t)) + "</td>"
        + "<td class='num'>" + taglibPct(t) + "</td>"
        + "<td>" + (off ? "已删除" : "有效") + "</td>"
        + "<td>" + del + "</td></tr>");
    });
  });
  var kw = $("taglib-kw").value.trim();
  if(!rows.length){
    var emptyMsg = taglibStoreId()
      ? "这个门店的客户还没有打上符合条件的企业标签"
      : (kw ? "没有符合条件的企业标签" : "暂无企业标签——请先点击「同步标签库」");
    box.innerHTML = '<tr><td colspan="6"><div class="empty">' + emptyMsg + "</div></td></tr>";
  }else{
    box.innerHTML = rows.join("");
  }
  var ruleRows = ruleItems.map(function(t){
    var zero = tagCustomerCnt(t) <= 0;
    return "<tr" + (zero ? " class='tag-row-zero'" : "") + ">"
      + "<td>" + esc(t.tag_name || t.tag_id || "（未命名）") + "</td>"
      + "<td class='num'>" + fmtNum(tagCustomerCnt(t)) + "</td>"
      + "<td class='num'>" + taglibPct(t) + "</td></tr>";
  });
  var ruleBox = $("tb-rule");
  if(!ruleRows.length){
    var ruleEmpty = $("taglib-status").value === "0"
      ? "规则组标签没有「已删除」状态，请把状态改回有效"
      : (taglibStoreId()
        ? "这个门店的客户还没有打上规则组标签"
        : (kw ? "没有符合条件的规则组标签" : "还没有读到规则组标签"));
    ruleBox.innerHTML = '<tr><td colspan="3"><div class="empty">' + ruleEmpty + "</div></td></tr>";
  }else{
    ruleBox.innerHTML = ruleRows.join("");
  }
  Array.prototype.forEach.call(box.querySelectorAll("[data-tdel]"), function(b){
    b.onclick = function(){
      var id = b.getAttribute("data-tdel");
      var t = null;
      taglibItems.forEach(function(item){ if(item.tag_id === id) t = item; });
      if(!t) return;
      if(confirm("确认删除企业标签「" + (t.tag_name || t.tag_id) + "」？该操作将写回企业微信并立即生效。")){
        deleteTag(t.tag_id);
      }
    };
  });
}
async function loadTagLib(force){
  var key = taglibScopeKey();
  if(!force && taglibCache && taglibCache.key === key){
    paintTagLib(taglibCache.data);
    return;
  }
  var box = $("taglib-groups");
  box.innerHTML = '<tr><td colspan="6"><div class="empty">加载中…</div></td></tr>';
  $("tb-rule").innerHTML = '<tr><td colspan="3"><div class="empty">加载中…</div></td></tr>';
  $("tb-tagana").innerHTML = '<tr><td colspan="4"><div class="empty">加载中…</div></td></tr>';
  try{
    var data = await fetchAllCorpTags(taglibScopeQuery());
    taglibCache = { key: key, data: data };
    paintTagLib(data);
  }catch(e){
    taglibCache = null;
    $("taglib-group-num").textContent = "—";
    $("taglib-tag-num").textContent = "—";
    if($("taglib-rule-num")) $("taglib-rule-num").textContent = "—";
    $("taglib-base-num").textContent = "—";
    box.innerHTML = '<tr><td colspan="6"><div class="empty">加载失败：' + esc(e.message) + "</div></td></tr>";
    $("tb-rule").innerHTML = '<tr><td colspan="3"><div class="empty">加载失败：' + esc(e.message) + "</div></td></tr>";
    $("tb-tagana").innerHTML = '<tr><td colspan="4"><div class="empty">加载失败：' + esc(e.message) + "</div></td></tr>";
  }
}

async function deleteTag(tag_id){
  try{
    var r = await api("DELETE", TAG_API + "/" + encodeURIComponent(tag_id));
    showMsg(r.message || "标签已删除");
    taglibCache = null;
    loadTagLib(true);
  }catch(e){
    showMsg("删除失败：" + e.message, "error");
  }
}

$("btn-taglib-search").onclick = function(){ loadTagLib(false); };
$("taglib-store").onchange = function(){ loadTagLib(false); };

$("btn-taglib-export").onclick = async function(){
  var btn = this;
  btn.disabled = true;
  try{
    if(!taglibCache || taglibCache.key !== taglibScopeKey()) await loadTagLib(true);
    if(!taglibCache){ showMsg("无可导出的标签", "error"); return; }
    var packed = taglibDataRows(taglibCache.data);
    var rows = [];
    packed.groups.forEach(function(g){
      g.tags.forEach(function(t){
        rows.push([
          csvSafe(g.name), csvSafe(g.id), csvSafe(t.tag_name || t.tag_id || ""),
          csvSafe(t.tag_id), t.status === 1 ? "有效" : "已删除",
          tagCustomerCnt(t), taglibPct(t)
        ]);
      });
    });
    if(!rows.length){ showMsg("无可导出的企业标签", "error"); return; }
    _downloadCsv("企业标签库" + taglibStorePart() + "_" + _csvDateTag() + ".csv",
      ["所属分组", "分组ID", "企业标签", "标签ID", "状态", "打标客户数", "占有效客户比"], rows);
    showMsg("已导出企业标签 " + rows.length + " 行");
  }catch(e){
    showMsg("导出失败：" + e.message, "error");
  }finally{
    btn.disabled = false;
  }
};
$("btn-rule-export").onclick = async function(){
  var btn = this;
  btn.disabled = true;
  try{
    if(!taglibCache || taglibCache.key !== taglibScopeKey()) await loadTagLib(true);
    if(!taglibCache){ showMsg("无可导出的规则组标签", "error"); return; }
    var items = taglibRuleItems(taglibCache.data);
    var rows = items.map(function(t){
      return [csvSafe(t.tag_name || t.tag_id || ""), tagCustomerCnt(t), taglibPct(t)];
    });
    if(!rows.length){ showMsg("无可导出的规则组标签", "error"); return; }
    _downloadCsv("规则组标签" + taglibStorePart() + "_" + _csvDateTag() + ".csv",
      ["规则组标签", "打标客户数", "占有效客户比"], rows);
    showMsg("已导出规则组标签 " + rows.length + " 行");
  }catch(e){
    showMsg("导出失败：" + e.message, "error");
  }finally{
    btn.disabled = false;
  }
};
$("taglib-kw").addEventListener("keydown", function(e){ if(e.key === "Enter") loadTagLib(false); });
$("btn-taglib-reset").onclick = function(){
  $("taglib-kw").value = ""; $("taglib-status").value = ""; $("taglib-store").value = "";
  loadTagLib(false); showMsg("筛选条件已重置");
};
$("btn-taglib-sync").onclick = async function(){
  if(!canSync()){ showMsg("无同步触发权限", "error"); return; }
  var btn = this;
  btnLoading(btn, true, "触发中…");
  try{
    var r = await api("POST", SYNC_API + "/tags", {});
    showMsg("标签库同步任务 #" + r.task_id + " 已开始，稍后刷新查看结果");
    taglibCache = null;
    setTimeout(function(){ loadTagLib(true); }, 1500);
  }catch(e){
    showMsg("同步触发失败：" + e.message, "error");
  }finally{
    btnLoading(btn, false);
  }
};
$("btn-taglib-new").onclick = async function(){
  if(!canWriteTags()){ showMsg("无标签管理权限", "error"); return; }
  // 分组下拉（来自已同步标签库的唯一分组）
  var sel = $("newtag-group");
  sel.innerHTML = '<option value="">（请选择分组）</option>';
  try{
    var data = await fetchAllCorpTags("&tag_type=1&status=1");
    var groups = {};
    (data.items || []).forEach(function(t){ if(t.group_id) groups[t.group_id] = t.group_name || t.group_id; });
    Object.keys(groups).sort(function(a, b){ return groups[a].localeCompare(groups[b], "zh"); }).forEach(function(gid){
      var op = document.createElement("option");
      op.value = gid;
      op.textContent = groups[gid];
      sel.appendChild(op);
    });
  }catch(e){ /* 分组加载失败不阻塞新建 */ }
  $("newtag-name").value = "";
  openModal("m-newtag");
};
$("btn-newtag-ok").onclick = async function(){
  var name = $("newtag-name").value.trim();
  if(name.length < 2){ showMsg("标签名至少 2 个字符", "error"); return; }
  var groupId = $("newtag-group").value || null;
  // 企业微信要求标签归属标签组（官方文档 92117），不支持独立标签
  if(!groupId){ showMsg("请选择分组：企业微信要求标签必须归属标签组", "error"); return; }
  if(name.length > 30){ showMsg("标签名最多 30 个字符（企业微信限制）", "error"); return; }
  var btn = this;
  btnLoading(btn, true, "创建中…");
  try{
    var r = await api("POST", TAG_API, { tag_name: name, group_id: groupId });
    showMsg("标签「" + r.tag_name + "」已写回企业微信（" + r.tag_id + "）");
    closeModal("m-newtag");
    taglibCache = null;
    loadTagLib(true);
  }catch(e){
    showMsg("新建失败：" + e.message, "error");
  }finally{
    btnLoading(btn, false);
  }
};

/* ================================================================
   W5：客户打标签 / 本地备注 弹窗
   ================================================================ */
var tagMarkCtx = null;   // {detail, libItems}

/* 标签库候选（企业标签 type=1；优先取页内缓存） */
async function fetchTagCandidates(){
  try{
    return await fetchAllCorpTags("&tag_type=1&status=1");
  }catch(e){
    return { items: [] };
  }
}

async function openTagMarkModal(external_userid){
  try{
    var detail = await api("GET", CUST_API + "/" + encodeURIComponent(external_userid));
    if(!(detail.follows || []).length){
      showMsg("该客户在您的可见域内无跟进成员，无法打标签", "error");
      return;
    }
    var lib = await fetchTagCandidates();
    var libItems = (lib.items || []).filter(function(t){ return t.status === 1; });
    if(!libItems.length){
      showMsg("企业标签库为空——请先在「企业标签库」页同步", "error");
      return;
    }
    tagMarkCtx = { detail: detail, libItems: libItems };
    $("tag-modal-title").textContent = "打标签 - " + (detail.name || external_userid);
    // 跟进成员选择（可见域内的跟进成员）
    var sel = $("tag-mark-member");
    sel.innerHTML = (detail.follows || []).map(function(f, i){
      return '<option value="' + esc(f.wecom_userid) + '">' + esc(f.member_name || f.wecom_userid)
        + "（" + esc(f.wecom_userid) + "）</option>";
    }).join("");
    // 分组 chips（当前客户标签预勾选）
    var current = {};
    (detail.tags || []).forEach(function(t){ current[t.tag_id] = true; });
    var groups = {};
    libItems.forEach(function(t){
      var gk = t.group_id || "__ungrouped";
      groups[gk] = groups[gk] || { name: t.group_name || "未分组", items: [] };
      groups[gk].items.push(t);
    });
    $("tag-mark-body").innerHTML = Object.keys(groups).map(function(gk, gi){
      var g = groups[gk];
      return '<div class="tag-group"><div class="tg-name">' + esc(g.name) + "</div>"
        + '<div class="chips" id="tgmk' + gi + '">'
        + g.items.map(function(t){
            var on = current[t.tag_id] ? " on" : "";
            return '<label class="tagpick' + on + '"><input type="checkbox" data-tid="' + esc(t.tag_id)
              + '"' + (current[t.tag_id] ? " checked" : "") + "> " + esc(t.tag_name) + "</label>";
          }).join("")
        + "</div></div>";
    }).join("");
    Array.prototype.forEach.call($("tag-mark-body").querySelectorAll(".tagpick"), function(lb){
      var cb = lb.querySelector("input");
      cb.addEventListener("change", function(){ lb.classList.toggle("on", cb.checked); });
    });
    openModal("m-tag");
  }catch(e){
    showMsg("打标签初始化失败：" + e.message, "error");
  }
}

$("btn-tag-mark-ok").onclick = async function(){
  if(!tagMarkCtx) return;
  var detail = tagMarkCtx.detail;
  var member = $("tag-mark-member").value;
  // 目标标签集（勾选项）；与当前标签集求差 → add/remove
  var target = {};
  Array.prototype.forEach.call($("tag-mark-body").querySelectorAll(".tagpick input"), function(cb){
    if(cb.checked) target[cb.dataset.tid] = true;
  });
  var current = {};
  (detail.tags || []).forEach(function(t){ current[t.tag_id] = true; });
  var addTag = [], removeTag = [];
  Object.keys(target).forEach(function(t){ if(!current[t]) addTag.push(t); });
  Object.keys(current).forEach(function(t){ if(!target[t]) removeTag.push(t); });
  if(!addTag.length && !removeTag.length){
    showMsg("标签未变化，无需写回");
    closeModal("m-tag");
    return;
  }
  var btn = this;
  btnLoading(btn, true, "写回中…");
  try{
    var r = await api("POST", CUST_API + "/" + encodeURIComponent(detail.external_userid) + "/tags",
      { wecom_userid: member, add_tag: addTag, remove_tag: removeTag });
    var parts = [];
    if(r.success_count) parts.push("成功 " + r.success_count);
    if(r.skipped_count) parts.push("跳过 " + r.skipped_count);
    if(r.failed_count) parts.push("失败 " + r.failed_count);
    showMsg(r.message + (parts.length ? "（" + parts.join(" / ") + "）" : ""), r.failed_count ? "error" : "success");
    closeModal("m-tag");
    loadCustomers();
  }catch(e){
    // 全部失败（502）或校验失败：给出可重试提示
    showMsg("写回失败：" + e.message + "（可重试）", "error");
  }finally{
    btnLoading(btn, false);
  }
};

var remarkCtx = null;   // {detail}

async function openRemarkModal(external_userid){
  try{
    var detail = await api("GET", CUST_API + "/" + encodeURIComponent(external_userid));
    if(!(detail.follows || []).length){
      showMsg("该客户在您的可见域内无跟进成员，无法编辑备注", "error");
      return;
    }
    remarkCtx = { detail: detail };
    $("remark-modal-title").textContent = "客户备注 - " + (detail.name || external_userid);
    var sel = $("remark-member");
    sel.innerHTML = (detail.follows || []).map(function(f){
      return '<option value="' + esc(f.wecom_userid) + '">' + esc(f.member_name || f.wecom_userid)
        + "（" + esc(f.wecom_userid) + "）</option>";
    }).join("");
    $("remark-text").value = detail.local_remark || "";
    openModal("m-remark");
  }catch(e){
    showMsg("备注初始化失败：" + e.message, "error");
  }
}

async function saveRemark(clear){
  if(!remarkCtx) return;
  var detail = remarkCtx.detail;
  var member = $("remark-member").value;
  var text = clear ? "" : $("remark-text").value.trim();
  try{
    var r = await api("PUT", CUST_API + "/" + encodeURIComponent(detail.external_userid) + "/remark",
      { wecom_userid: member, remark: text });
    showMsg(r.message || "本地备注已保存");
    closeModal("m-remark");
    loadCustomers();
  }catch(e){
    showMsg("备注保存失败：" + e.message, "error");
  }
}

$("btn-remark-save").onclick = function(){ saveRemark(false); };
$("btn-remark-clear").onclick = function(){
  if(!remarkCtx) return;
  $("remark-text").value = "";
  saveRemark(true);
};

/* ================================================================
   页面⓪a：客户群管理（W6，行级按群主归属过滤由后端 SQL 层注入）
   ================================================================ */
var groupPage = 1, groupTotalPages = 1, groupPageSize = 10; /* D3-2 */
var groupFilterLoaded = false;

var GROUP_STATUS_TAG = { 1: '<span class="tag success">正常</span>', 0: '<span class="tag neutral">已解散</span>' };

/* 群主筛选下拉（取自可见域内的成员） */
async function loadGroupFilterOptions(){
  if(groupFilterLoaded) return;
  groupFilterLoaded = true;
  try{
    var data = await api("GET", SYNC_API + "/members?page=1&page_size=100&status=1");
    var sel = $("group-owner");
    (data.items || []).forEach(function(m){
      var op = document.createElement("option");
      op.value = m.wecom_userid;
      op.textContent = (m.name || m.wecom_userid) + "（" + m.wecom_userid + "）";
      sel.appendChild(op);
    });
  }catch(e){ /* 筛选选项加载失败不阻塞列表 */ }
  await loadGroupStoreOptions();
}

/* 所属门店选项：仅含当前账号可见范围内有群的门店（后端按「群主归属门店」解析，随行级可见域收窄）。
   首次进页与手动「刷新」时重载，保证同步后选项与群数是最新的；重载时保留已选门店 */
async function loadGroupStoreOptions(){
  try{
    var data2 = await api("GET", GROUP_API + "/store-options");
    var sel2 = $("group-store");
    var cur = sel2.value;
    sel2.innerHTML = '<option value="">全部门店</option>';
    (data2.items || []).forEach(function(s){
      var op = document.createElement("option");
      op.value = s.dept_id;
      op.textContent = s.group_count != null ? s.name + "（" + s.group_count + "）" : s.name;
      sel2.appendChild(op);
    });
    sel2.value = cur; // 重载选项时保留已选门店（已不在选项内则自动回落「全部门店」）
    if(cur && sel2.value !== cur) loadGroups(); // 已选门店已无可见群 → 回落「全部门店」后同步刷新列表
  }catch(e){ /* 同上 */ }
}

/* 当前是否带任何筛选条件（决定空状态文案：筛选无结果 / 从未同步） */
function groupHasFilter(){
  return !!($("group-kw").value.trim() || $("group-owner").value || $("group-store").value ||
    $("group-mc-min").value !== "" || $("group-mc-max").value !== "" ||
    $("group-date-start").value || $("group-date-end").value || $("group-status").value !== "");
}

function canGroupMark(){
  return !!(ME && ME.perms && ME.perms.indexOf("wecom:group:mark") >= 0);
}

async function loadGroups(p){
  if(p !== undefined) groupPage = p;
  var url = GROUP_API + "?page=" + groupPage + "&page_size=" + groupPageSize;
  var kw = $("group-kw").value.trim();
  if(kw) url += "&keyword=" + encodeURIComponent(kw);
  var ow = $("group-owner").value;
  if(ow) url += "&owner_userid=" + encodeURIComponent(ow);
  var sd = $("group-store").value;
  if(sd) url += "&store_dept_id=" + encodeURIComponent(sd);
  var mcMin = $("group-mc-min").value;
  if(mcMin !== "") url += "&member_count_min=" + encodeURIComponent(mcMin);
  var mcMax = $("group-mc-max").value;
  if(mcMax !== "") url += "&member_count_max=" + encodeURIComponent(mcMax);
  var d1 = $("group-date-start").value;
  if(d1) url += "&create_time_start=" + d1;
  var d2 = $("group-date-end").value;
  if(d2) url += "&create_time_end=" + d2;
  var st = $("group-status").value;
  if(st !== "") url += "&status=" + st;
  try{
    var data = await api("GET", url);
    groupTotalPages = Math.max(1, Math.ceil(data.total / groupPageSize));
    if(groupPage > groupTotalPages){ groupPage = groupTotalPages; return loadGroups(); }
    $("group-total").textContent = "共 " + data.total + " 条";
    $("group-cur").textContent = groupPage + " / " + groupTotalPages;
    $("group-prev").disabled = groupPage <= 1;
    $("group-next").disabled = groupPage >= groupTotalPages;
    var tb = $("tb-group");
    window.__groupRows = data.items || [];
    if(!window.__groupRows.length){
      tb.innerHTML = '<tr><td colspan="11"><div class="empty">' +
        (groupHasFilter() ? "暂无符合筛选条件的客户群" : "暂无客户群——请点击右上角「同步客户群」（需已配置自建应用 Secret）") +
        '</div></td></tr>';
      return;
    }
    tb.innerHTML = window.__groupRows.map(function(g, i){
      return "<tr>"
        + "<td><input type='checkbox' data-gsel='" + i + "'" + (groupSel[g.chat_id] ? " checked" : "") + "></td>"
        + "<td><div style='display:flex;align-items:center;gap:8px'>"
        +   "<span class='avatar' style='width:28px;height:28px;font-size:13px'>群</span>"
        +   "<span class='cell-main'>" + esc(g.name || "（未命名群）") + "</span></div></td>"
        + "<td title=\"" + esc(g.chat_id) + "\">" + esc(maskEuid(g.chat_id)) + "</td>"
        + "<td>" + esc(g.owner_name || g.owner) + (g.owner_name ? "（" + esc(g.owner) + "）" : "") + "</td>"
        + "<td>" + (g.store_name ? esc(g.store_name) : "<span class=\"cell-sub\">—</span>") + "</td>"
        + "<td>" + (g.tags && g.tags.length ? esc(g.tags.join("、")) : "<span class=\"cell-sub\">—</span>") + "</td>"
        + "<td class='num'>" + g.member_count + "</td>"
        + "<td>" + fmtTime(g.create_time) + "</td>"
        + "<td>" + (GROUP_STATUS_TAG[g.status] || esc(String(g.status))) + "</td>"
        + "<td>" + fmtTime(g.sync_time) + "</td>"
        + "<td><button class='tbtn' data-gdetail='" + i + "'>详情</button>"
        + (canGroupMark() ? " <button class='tbtn' data-gtag='" + i + "'>标签</button>" : "")
        + "</td>"
        + "</tr>";
    }).join("");
    Array.prototype.forEach.call(tb.querySelectorAll("[data-gdetail]"), function(b){
      b.onclick = function(){ openGroupDetail(window.__groupRows[parseInt(b.dataset.gdetail, 10)].chat_id); };
    });
    /* G-01 群标签：本地维护（整体替换） */
    Array.prototype.forEach.call(tb.querySelectorAll("[data-gtag]"), function(b){
      b.onclick = function(){ openGroupTag(parseInt(b.dataset.gtag, 10)); };
    });
    /* D3-2 批量选择：行勾选 / 表头全选状态联动 */
    Array.prototype.forEach.call(tb.querySelectorAll("[data-gsel]"), function(cb){
      cb.onchange = function(){
        var r = window.__groupRows[parseInt(cb.dataset.gsel, 10)];
        bulkToggleRow(groupSel, r, "chat_id", cb.checked);
        bulkSync("group", groupSel, window.__groupRows, "chat_id");
      };
    });
    bulkSync("group", groupSel, window.__groupRows, "chat_id");
  }catch(e){
    $("tb-group").innerHTML = '<tr><td colspan="11"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

/* ===== G-01 群标签（本地维护，整体替换） ===== */
function openGroupTag(i){
  var g = window.__groupRows[i];
  if(!g) return;
  $("grouptag-name").textContent = g.name || "（未命名群）";
  $("grouptag-input").value = (g.tags || []).join("、");
  $("grouptag-input").dataset.chatId = g.chat_id;
  openModal("m-grouptag");
}

$("btn-grouptag-save").onclick = async function(){
  var chatId = $("grouptag-input").dataset.chatId;
  if(!chatId){ showMsg("缺少群 chat_id", "error"); return; }
  var raw = $("grouptag-input").value.trim();
  var tags = raw ? raw.split(/[、,，;；\s]+/).map(function(s){ return s.trim(); }).filter(function(s){ return s; }) : [];
  if(tags.length > 20){ showMsg("标签最多 20 个", "error"); return; }
  var btn = this;
  btnLoading(btn, true, "保存中…");
  try{
    var r = await api("PUT", GROUP_API + "/" + encodeURIComponent(chatId) + "/tags", { tags: tags });
    closeModal("m-grouptag");
    showMsg("群标签已保存（" + r.tags.length + " 个）");
    loadGroups();
  }catch(e){
    showMsg("保存失败：" + e.message, "error");
  }finally{
    btnLoading(btn, false);
  }
};
$("grouptag-input").addEventListener("keydown", function(e){ if(e.key === "Enter"){ $("btn-grouptag-save").click(); } });

$("btn-group-search").onclick = function(){ groupPage = 1; loadGroups(); };
/* 按月筛选：选中月份自动填充建群起止日期并触发群列表查询 */
buildMonthOptions($("group-month"));
$("group-month").onchange = function(){ applyMonthRange(this.value, "group-date-start", "group-date-end", false); if(this.value){ groupPage = 1; loadGroups(); } };
$("group-kw").addEventListener("keydown", function(e){ if(e.key === "Enter"){ groupPage = 1; loadGroups(); } });
/* 门店下拉切换即时生效，并回到第 1 页 */
$("group-store").addEventListener("change", function(){ groupPage = 1; loadGroups(); });
$("btn-group-reset").onclick = function(){
  $("group-kw").value = ""; $("group-owner").value = ""; $("group-store").value = "";
  $("group-mc-min").value = ""; $("group-mc-max").value = "";
  $("group-date-start").value = ""; $("group-date-end").value = ""; $("group-status").value = ""; $("group-month").value = "";
  groupPage = 1; loadGroups(); showMsg("筛选条件已重置");
};
$("group-prev").onclick = function(){ if(groupPage > 1){ groupPage--; loadGroups(); } };
$("group-next").onclick = function(){ if(groupPage < groupTotalPages){ groupPage++; loadGroups(); } };
$("btn-group-refresh").onclick = function(){
  loadGroups();
  loadGroupStoreOptions(); // 门店选项与群数随刷新一起更新
};
$("btn-group-sync").onclick = async function(){
  if(!canSync()){ showMsg("无同步触发权限", "error"); return; }
  var btn = this;
  btnLoading(btn, true, "触发中…");
  try{
    var r = await api("POST", SYNC_API + "/groups", {});
    showMsg("客户群同步任务 #" + r.task_id + " 已开始，稍后刷新查看结果");
    setTimeout(function(){ loadGroups(); }, 1500);
  }catch(e){
    showMsg("同步触发失败：" + e.message, "error");
  }finally{
    btnLoading(btn, false);
  }
};

/* ---------- 客户群详情弹窗（成员身份徽标 + unionid 脱敏） ---------- */
async function openGroupDetail(chat_id){
  try{
    var d = await api("GET", GROUP_API + "/" + encodeURIComponent(chat_id));
    renderGroupDetail(d);
    openModal("m-groupdetail");
  }catch(e){
    showMsg("客户群详情加载失败：" + e.message, "error");
  }
}

var MEMBER_TYPE_LABEL = {1: "企业成员", 2: "外部联系人"};

function renderGroupDetail(d){
  var body = $("group-detail-body");
  var hd = '<div class="dhd" style="display:flex;align-items:center;gap:10px">'
    + "<span class='avatar' style='width:44px;height:44px;font-size:18px'>群</span>"
    + "<div><div class='dname' style='font-size:15px;font-weight:600'>" + esc(d.name || "（未命名群）")
    +   (d.status === 0 ? " <span class='tag neutral' style='margin-left:6px;vertical-align:2px'>已解散</span>" : " <span class='tag success' style='margin-left:6px;vertical-align:2px'>正常</span>")
    + "</div>"
    + "<div style='margin-top:6px;font-size:13px;color:var(--text-3)'>群主："
    +   esc(d.owner_name || d.owner) + (d.owner_name ? "（" + esc(d.owner) + "）" : "")
    + " · 成员 " + d.member_count + " 人</div></div>"
    + "</div>";
  var grid = '<div class="info-grid" style="display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-top:14px">'
    + "<div><div class='tip'>chat_id</div><div style='font-size:13px;word-break:break-all'>" + esc(d.chat_id) + "</div></div>"
    + "<div><div class='tip'>建群时间</div><div style='font-size:13px'>" + fmtTime(d.create_time) + "</div></div>"
    + "<div><div class='tip'>最近同步</div><div style='font-size:13px'>" + fmtTime(d.sync_time) + "</div></div>"
    + "<div style='grid-column:span 3'><div class='tip'>群公告</div><div style='font-size:13px;white-space:pre-wrap'>"
    +   (d.notice ? esc(d.notice) : "—") + "</div></div>"
    + "</div>";
  var memberRows = (d.members || []).map(function(m){
    var typeBadge = m.member_type === 2
      ? '<span class="tag neutral">外部</span>'
      : '<span class="tag primary">内部</span>';
    var unionidCell = m.member_type === 2
      ? (m.unionid_masked ? esc(m.unionid_masked) : '<span class="cell-sub">—</span>')
      : '<span class="cell-sub">—</span>';
    return "<tr>"
      + "<td>" + (m.member_name ? esc(m.member_name) + "（" : "")
      +   "<span style='color:var(--text-3)'>" + esc(maskEuid(m.member_userid)) + "</span>"
      +   (m.member_name ? "）" : "")
      + (m.status === 0 ? ' <span class="tag danger">已退群</span>' : "") + "</td>"
      + "<td>" + typeBadge + " <span class='cell-sub'>" + (MEMBER_TYPE_LABEL[m.member_type] || "未知") + "</span></td>"
      + "<td>" + unionidCell + "</td>"
      + "<td>" + fmtTime(m.join_time) + "</td>"
      + "</tr>";
  }).join("") || '<tr><td colspan="4"><div class="empty">暂无成员</div></td></tr>';
  var pane = '<div style="margin-top:16px"><div class="tip" style="margin-bottom:6px">群成员（' + (d.members || []).length + "）</div>"
    + "<table class='minitbl'><thead><tr><th>成员</th><th>身份</th><th>unionid</th><th>入群时间</th></tr></thead>"
    + "<tbody>" + memberRows + "</tbody></table></div>"
    + '<div class="tip" style="margin-top:12px">外部成员 unionid 默认脱敏展示；群解散与成员退出在下次同步时软失效（保留历史）。</div>';
  body.innerHTML = hd + grid + pane;
}

/* ================================================================
   触达运营 · 群发任务（W7：列表 + 4 步创建向导 + 详情 + 频控风险）
   ================================================================ */
var msgPage = 1, msgTotalPages = 1;
var msgDetailId = 0;         // 当前详情任务 id
var msgDetailPage = 1, msgDetailTotalPages = 1;

/* 状态徽标（交互原型 STMAP：待确认橙 / 确认中蓝 / 完成绿 / 部分完成橙 / 取消灰） */
var MSG_STATUS_TAG = {
  created:   '<span class="tag warning">待成员确认</span>',
  confirming:'<span class="tag primary">成员确认中</span>',
  done:      '<span class="tag success">已完成</span>',
  partial:   '<span class="tag warning">部分完成</span>',
  canceled:  '<span class="tag neutral">已取消</span>',
  failed:    '<span class="tag danger">创建失败</span>'
};
var MSG_CHAT_TYPE_LABEL = { single: "发客户", group: "发客户群" };
var MSG_TARGET_LABEL = { specify: "指定目标", tag: "按标签", all: "全部客户" };
/* 企微回执状态码（0 待发送 / 1 已发送 / 2-4 失败态，联调固化口径） */
var MSG_SEND_STATE_LABEL = {
  0: "待发送", 1: "已发送",
  2: "非好友失败", 3: "客户已收到", 4: "已收其他消息"
};
var MSG_SEND_STATE_TAG = {
  0: '<span class="tag neutral">待发送</span>',
  1: '<span class="tag success">已发送</span>',
  2: '<span class="tag danger">非好友失败</span>',
  3: '<span class="tag warning">客户已收到</span>',
  4: '<span class="tag warning">已收其他消息</span>'
};

function canCreateMsg(){
  return !!(ME && ME.perms && ME.perms.indexOf("wecom:msg:create") >= 0);
}

/* ---------- 任务列表 ---------- */
async function loadMsgTasks(p){
  if(p !== undefined) msgPage = p;
  var url = MSG_API + "?page=" + msgPage + "&page_size=10";
  var kw = $("msg-kw").value.trim();
  if(kw) url += "&keyword=" + encodeURIComponent(kw);
  var ct = $("msg-ctype").value;
  if(ct) url += "&chat_type=" + ct;
  var st = $("msg-status").value;
  if(st) url += "&status=" + st;
  var d1 = $("msg-date-start").value;
  if(d1) url += "&create_time_start=" + d1;
  var d2 = $("msg-date-end").value;
  if(d2) url += "&create_time_end=" + d2;
  try{
    var data = await api("GET", url);
    msgTotalPages = Math.max(1, Math.ceil(data.total / 10));
    if(msgPage > msgTotalPages){ msgPage = msgTotalPages; return loadMsgTasks(); }
    $("msg-total").textContent = "共 " + data.total + " 条";
    $("msg-cur").textContent = msgPage + " / " + msgTotalPages;
    $("msg-prev").disabled = msgPage <= 1;
    $("msg-next").disabled = msgPage >= msgTotalPages;
    var tb = $("tb-msg");
    window.__msgRows = data.items || [];
    if(!window.__msgRows.length){
      tb.innerHTML = '<tr><td colspan="9"><div class="empty">暂无群发任务——点击右上角「新建群发」创建（需群发创建权限）</div></td></tr>';
      return;
    }
    tb.innerHTML = window.__msgRows.map(function(t, i){
      var ops = "<button class='tbtn' data-mdetail='" + i + "'>详情</button>";
      if(t.status === "created" && canCreateMsg()){
        ops += " <button class='tbtn' data-mcancel='" + t.id + "'>取消</button>";
      }
      var statusCell = (MSG_STATUS_TAG[t.status] || esc(t.status))
        + (t.status === "failed" && t.fail_errcode != null
          ? " <span class='cell-sub'>errcode " + esc(String(t.fail_errcode)) + "</span>" : "");
      var nameCell = "<div class='cell-main'>" + esc(t.task_name) + "</div>"
        + (t.risk_noted ? " <span class='tag warning' style='margin-top:4px;display:inline-block'>频控已确认</span>" : "");
      return "<tr>"
        + "<td>" + nameCell + "</td>"
        + "<td>" + esc(MSG_CHAT_TYPE_LABEL[t.chat_type] || t.chat_type) + "</td>"
        + "<td>" + esc(MSG_TARGET_LABEL[t.target_type] || t.target_type) + "</td>"
        + "<td>" + (t.target_type === "specify" ? t.target_count : "—") + "</td>"
        + "<td>" + t.sender_count + "</td>"
        + "<td>" + statusCell + "</td>"
        + "<td>" + esc(t.creator_name || "-") + "</td>"
        + "<td>" + fmtTime(t.create_time) + "</td>"
        + "<td>" + ops + "</td>"
        + "</tr>";
    }).join("");
    Array.prototype.forEach.call(tb.querySelectorAll("[data-mdetail]"), function(b){
      b.onclick = function(){ openMsgDetail(window.__msgRows[parseInt(b.dataset.mdetail, 10)].id); };
    });
    Array.prototype.forEach.call(tb.querySelectorAll("[data-mcancel]"), function(b){
      b.onclick = function(){ cancelMsgTask(parseInt(b.dataset.mcancel, 10)); };
    });
  }catch(e){
    $("tb-msg").innerHTML = '<tr><td colspan="9"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

$("btn-msg-search").onclick = function(){ msgPage = 1; loadMsgTasks(); };
/* 按月筛选：选中月份自动填充创建起止日期并触发群发任务查询 */
buildMonthOptions($("msg-month"));
$("msg-month").onchange = function(){ applyMonthRange(this.value, "msg-date-start", "msg-date-end", false); if(this.value){ msgPage = 1; loadMsgTasks(); } };
$("msg-kw").addEventListener("keydown", function(e){ if(e.key === "Enter"){ msgPage = 1; loadMsgTasks(); } });
$("btn-msg-reset").onclick = function(){
  $("msg-kw").value = ""; $("msg-ctype").value = ""; $("msg-status").value = "";
  $("msg-date-start").value = ""; $("msg-date-end").value = ""; $("msg-month").value = "";
  msgPage = 1; loadMsgTasks(); showMsg("筛选条件已重置");
};
$("msg-prev").onclick = function(){ if(msgPage > 1){ msgPage--; loadMsgTasks(); } };
$("msg-next").onclick = function(){ if(msgPage < msgTotalPages){ msgPage++; loadMsgTasks(); } };
$("btn-msg-refresh").onclick = function(){ loadMsgTasks(); };
$("btn-msg-new").onclick = function(){
  if(!canCreateMsg()){ showMsg("无群发创建权限", "error"); return; }
  resetMsgWizard();
  openModal("m-msgnew");
};

/* ---------- 4 步创建向导 ---------- */
var msgWizardStep = 1;

function msgWizardChatType(){
  var radios = document.getElementsByName("msgnew-ctype");
  for(var i = 0; i < radios.length; i++){ if(radios[i].checked) return radios[i].value; }
  return "single";
}

function resetMsgWizard(){
  msgWizardStep = 1;
  $("msgnew-name").value = "";
  $("msgnew-ttype").value = "specify";
  $("msgnew-targets").value = "";
  $("msgnew-tags").value = "";
  $("msgnew-text").value = "";
  $("msgnew-atts").value = "";
  $("msgnew-senders").value = "";
  setSwitch($("msgnew-allow"), true);
  $("msgnew-title").textContent = "新建群发任务";
  renderMsgWizardStep();
}

function renderMsgWizardStep(){
  for(var i = 1; i <= 4; i++){
    $("msgnew-p" + i).style.display = (i === msgWizardStep) ? "" : "none";
    $("msg-step-" + i).className = (i === msgWizardStep) ? "tag primary" : "tag neutral";
  }
  $("btn-msgnew-prev").style.display = (msgWizardStep > 1) ? "" : "none";
  $("btn-msgnew-next").textContent = (msgWizardStep === 4) ? "创建任务" : "下一步";
  // 圈选步骤的动态文案（类型决定目标键）
  var ct = msgWizardChatType();
  $("msgnew-specify-label").textContent = ct === "group" ? "目标客户群" : "目标客户";
  $("msgnew-targets").placeholder = ct === "group"
    ? "每行一个 chat_id（≤2000）" : "每行一个 external_userid（≤1 万）";
  $("msgnew-specify-tip").textContent = ct === "group"
    ? "圈选群须为可见域内群主名下的正常群；超出部分自动过滤，全部无效将拒绝创建。"
    : "圈选客户须在可见域内且被发送成员跟进；超出部分自动过滤，全部无效将拒绝创建。";
  var tt = $("msgnew-ttype").value;
  $("msgnew-specify-row").style.display = (tt === "specify") ? "" : "none";
  $("msgnew-tag-row").style.display = (tt === "tag") ? "" : "none";
}

$("msgnew-ttype").onchange = renderMsgWizardStep;
Array.prototype.forEach.call(document.getElementsByName("msgnew-ctype"), function(r){
  r.onchange = renderMsgWizardStep;
});
$("msgnew-allow").onclick = function(){
  this.classList.toggle("on");
};

function parseMsgWizardLines(text){
  return text.split(/\r?\n/).map(function(s){ return s.trim(); })
    .filter(function(s){ return s.length > 0; });
}

function validateMsgWizardStep(){
  if(msgWizardStep === 1){
    if(!$("msgnew-name").value.trim()){ showMsg("请填写任务名称", "error"); return false; }
  }else if(msgWizardStep === 2){
    var tt = $("msgnew-ttype").value;
    if(tt === "specify" && !parseMsgWizardLines($("msgnew-targets").value).length){
      showMsg("请填写至少一个目标", "error"); return false;
    }
    if(tt === "tag" && !parseMsgWizardLines($("msgnew-tags").value).length){
      showMsg("请填写至少一组标签 id", "error"); return false;
    }
  }else if(msgWizardStep === 3){
    var text = $("msgnew-text").value;
    var bytes = new Blob([text]).size;   // UTF-8 字节数（中文每字 3 字节）
    if(!text.trim() && !$("msgnew-atts").value.trim()){
      showMsg("文本与附件至少填写一项", "error"); return false;
    }
    if(bytes > 4000){
      showMsg("文本超限：" + bytes + " 字节 > 4000 字节", "error"); return false;
    }
    if($("msgnew-atts").value.trim()){
      try{
        var atts = JSON.parse($("msgnew-atts").value);
        if(!Array.isArray(atts)) throw new Error("非数组");
        if(atts.length > 9){ showMsg("附件最多 9 个（当前 " + atts.length + "）", "error"); return false; }
        var types = ["image", "link", "miniprogram", "video", "file"];
        for(var i = 0; i < atts.length; i++){
          if(!atts[i] || types.indexOf(atts[i].msgtype) < 0){
            showMsg("附件 " + (i + 1) + " 缺少合法 msgtype", "error"); return false;
          }
        }
      }catch(e){
        showMsg("附件 JSON 格式错误：" + e.message, "error"); return false;
      }
    }
  }else if(msgWizardStep === 4){
    var senders = parseMsgWizardLines($("msgnew-senders").value);
    if(!senders.length){ showMsg("请填写至少一名发送成员", "error"); return false; }
    if(msgWizardChatType() === "group" && senders.length > 1){
      showMsg("发客户群时发送成员必须恰好 1 人", "error"); return false;
    }
  }
  return true;
}

$("btn-msgnew-prev").onclick = function(){
  if(msgWizardStep > 1){ msgWizardStep--; renderMsgWizardStep(); }
};

$("btn-msgnew-next").onclick = async function(){
  if(!validateMsgWizardStep()) return;
  if(msgWizardStep < 4){
    msgWizardStep++;
    renderMsgWizardStep();
    return;
  }
  // 第 4 步 → 提交创建
  await submitMsgCreate(false);
};

function buildMsgCreatePayload(force){
  var ct = msgWizardChatType();
  var tt = $("msgnew-ttype").value;
  var payload = {
    task_name: $("msgnew-name").value.trim(),
    chat_type: ct,
    target_type: tt,
    sender_userids: parseMsgWizardLines($("msgnew-senders").value),
    allow_select: $("msgnew-allow").classList.contains("on"),
    text: $("msgnew-text").value.trim() || null,
    force: !!force
  };
  if(tt === "specify"){
    if(ct === "group") payload.chat_ids = parseMsgWizardLines($("msgnew-targets").value);
    else payload.external_userids = parseMsgWizardLines($("msgnew-targets").value);
  }else if(tt === "tag"){
    payload.tag_filter = parseMsgWizardLines($("msgnew-tags").value).map(function(line){
      return line.split(/[,，;；\s]+/).filter(Boolean);
    });
  }
  if($("msgnew-atts").value.trim()){
    payload.attachments = JSON.parse($("msgnew-atts").value);
  }
  return payload;
}

/* 创建提交：409 → 风险弹窗 → force 重试 */
async function submitMsgCreate(force){
  var btn = $("btn-msgnew-next");
  btnLoading(btn, true, "创建中…");
  try{
    var r = await api("POST", MSG_API, buildMsgCreatePayload(force));
    closeModal("m-msgnew");
    closeModal("m-msgrisk");
    showMsg(r.message || "群发任务已创建");
    msgPage = 1;
    loadMsgTasks();
  }catch(e){
    if(e.status === 409 && e.data && typeof e.data === "object"){
      // 频控超限：风险确认弹窗（仍要创建 → force=true 重试）
      renderMsgRisk(e.data);
      openModal("m-msgrisk");
    }else{
      showMsg("创建失败：" + e.message, "error");
    }
  }finally{
    btnLoading(btn, false, "下一步");
  }
}

function renderMsgRisk(d){
  var samples = (d.over_limit_samples || []).map(function(s){ return esc(maskEuid(s)); });
  $("msgrisk-body").innerHTML =
    '<div class="alert warn" style="display:flex;gap:8px">'
    + '<svg class="ico"><use href="#i-warn"/></svg>'
    + "<div>" + esc(d.message || "部分目标本月接收数将超过频控上限")
    + "<div style='margin-top:4px'>上限（当月天数）：<b>" + esc(String(d.limit)) + "</b> 条/目标 · 超限目标 <b>"
    + esc(String(d.over_limit_count)) + "</b> 个</div>"
    + (samples.length ? "<div style='margin-top:4px;font-size:12px'>样例：" + samples.join("、") + "</div>" : "")
    + "</div></div>"
    + '<div class="tip" style="margin-top:10px">超出频控的目标，企业微信将拒绝向其发送本月后续消息（本地仍会创建任务并记录风险确认）。确认继续请点击「仍要创建」。</div>';
}

$("btn-msgrisk-force").onclick = async function(){
  btnLoading(this, true, "创建中…");
  try{
    await submitMsgCreate(true);
  }finally{
    btnLoading(this, false, "仍要创建");
  }
};

/* ---------- 任务详情（三要素 + 成员状态 + 触达明细） ---------- */
async function openMsgDetail(id){
  msgDetailId = id;
  msgDetailPage = 1;
  await renderMsgDetail();
  openModal("m-msgdetail");
}

async function renderMsgDetail(){
  try{
    var d = await api("GET", MSG_API + "/" + msgDetailId);
    window.__msgDetail = d;
    var s = d.stats || {};
    var hd = '<div class="dhd" style="display:flex;align-items:center;gap:10px">'
      + "<span class='avatar' style='width:44px;height:44px;font-size:18px'>发</span>"
      + "<div><div class='dname' style='font-size:15px;font-weight:600'>" + esc(d.task_name)
      + " " + (MSG_STATUS_TAG[d.status] || esc(d.status)) + "</div>"
      + "<div style='margin-top:6px;font-size:13px;color:var(--text-3)'>"
      + esc(MSG_CHAT_TYPE_LABEL[d.chat_type] || d.chat_type) + " · "
      + esc(MSG_TARGET_LABEL[d.target_type] || d.target_type) + " · "
      + "创建人 " + esc(d.creator_name || "-") + " · " + fmtTime(d.create_time)
      + (d.msgid ? " · msgid <span style='word-break:break-all'>" + esc(d.msgid) + "</span>" : "")
      + "</div></div></div>";
    // 三要素统计卡片（PRD M-04：已发送成员 / 触达客户 / 未发送成员）
    var cards = '<div class="md-kpis md-kpis4" style="margin-top:14px">'
      + statCard("已发送成员", s.sent_members + " / " + s.total_members, "人")
      + statCard("触达客户数", s.touched_customers, "个")
      + statCard("未发送成员", s.pending_members, "人")
      + statCard("发送失败成员", s.failed_members, "人")
      + "</div>";
    var cfg = '<div class="info-grid md-cfg" style="margin-top:14px">'
      + "<div style='grid-column:span 3'><div class='tip'>文本内容</div>"
      + "<div style='font-size:13px;white-space:pre-wrap'>" + (d.text ? esc(d.text) : "—") + "</div></div>"
      + "<div><div class='tip'>附件</div><div style='font-size:13px'>"
      + ((d.attachments || []).length ? esc(String(d.attachments.length)) + " 个（" + d.attachments.map(function(a){ return a.msgtype; }).join("、") + "）" : "—") + "</div></div>"
      + "<div><div class='tip'>允许成员重选</div><div style='font-size:13px'>" + (d.allow_select ? "是" : "否") + "</div></div>"
      + "<div><div class='tip'>取消时间</div><div style='font-size:13px'>" + fmtTime(d.cancel_time) + "</div></div>"
      + "</div>";
    if(d.fail_errmsg){
      cfg += '<div class="alert warn" style="margin-top:10px"><svg class="ico"><use href="#i-warn"/></svg>'
        + "企微创建失败：errcode=" + esc(String(d.fail_errcode)) + " " + esc(d.fail_errmsg) + "</div>";
    }
    // 成员状态表
    var memberRows = (d.members || []).map(function(m){
      return "<tr>"
        + "<td>" + (m.member_name ? esc(m.member_name) + "（" : "")
        + "<span style='color:var(--text-3)'>" + esc(maskEuid(m.member_userid)) + "</span>"
        + (m.member_name ? "）" : "") + "</td>"
        + "<td>" + (MSG_SEND_STATE_TAG[m.send_status] || esc(String(m.send_status))) + "</td>"
        + "<td>" + m.touch_count + "</td>"
        + "<td>" + fmtTime(m.send_time) + "</td>"
        + "</tr>";
    }).join("") || '<tr><td colspan="4"><div class="empty">暂无成员回执（任务刚创建或未开始轮询，可点击「刷新回执」）</div></td></tr>';
    var memberPane = '<div style="margin-top:16px"><div class="tip" style="margin-bottom:6px">发送成员状态（'
      + (d.members || []).length + " / " + s.total_members + " 已回执）</div>"
      + "<table class='minitbl'><thead><tr><th>成员</th><th>发送状态</th><th>触达数</th><th>发送时间</th></tr></thead>"
      + "<tbody>" + memberRows + "</tbody></table></div>";
    // 触达明细容器（分页拉取）
    var detailPane = '<div style="margin-top:16px"><div class="tip" style="margin-bottom:6px">触达明细（客户/群可追溯）</div>'
      + '<div id="msg-sendresult-body"><div class="empty">加载中…</div></div></div>';
    $("msg-detail-body").innerHTML = hd + cards + cfg + memberPane + detailPane;
    // 取消按钮显隐：仅「待成员确认」且本人可操作
    $("btn-msgdetail-cancel").style.display = (d.status === "created" && canCreateMsg()) ? "" : "none";
    await loadMsgSendResult();
  }catch(e){
    $("msg-detail-body").innerHTML = '<div class="empty">详情加载失败：' + esc(e.message) + "</div>";
  }
}

function statCard(label, value, unit){
  return "<div style='padding:10px 12px;border:1px solid var(--border-3);border-radius:6px;text-align:center'>"
    + "<div class='tip'>" + label + "</div>"
    + "<div style='font-size:20px;font-weight:600;color:var(--primary)'>" + value + " <span style='font-size:12px;color:var(--text-3)'>" + unit + "</span></div>"
    + "</div>";
}

async function loadMsgSendResult(){
  var box = $("msg-sendresult-body");
  if(!box) return;
  try{
    var url = MSG_API + "/" + msgDetailId + "/send-result?page=" + msgDetailPage + "&page_size=10";
    var data = await api("GET", url);
    msgDetailTotalPages = Math.max(1, Math.ceil(data.total / 10));
    $("msgdetail-pageinfo").textContent = "触达明细共 " + data.total + " 条 · 第 " + msgDetailPage + " / " + msgDetailTotalPages + " 页";
    $("msgdetail-prev").disabled = msgDetailPage <= 1;
    $("msgdetail-next").disabled = msgDetailPage >= msgDetailTotalPages;
    var rows = (data.items || []).map(function(r){
      var target = r.external_userid
        ? (r.customer_name ? esc(r.customer_name) + "（" : "")
          + "<span style='color:var(--text-3)'>" + esc(maskEuid(r.external_userid)) + "</span>"
          + (r.customer_name ? "）" : "")
        : (r.group_name ? esc(r.group_name) + "（" : "")
          + "<span style='color:var(--text-3)'>" + esc(maskEuid(r.chat_id || "")) + "</span>"
          + (r.group_name ? "）" : "");
      return "<tr>"
        + "<td>" + (r.member_name ? esc(r.member_name) + "（" : "")
        + "<span style='color:var(--text-3)'>" + esc(maskEuid(r.member_userid)) + "</span>"
        + (r.member_name ? "）" : "") + "</td>"
        + "<td>" + target + "</td>"
        + "<td>" + (MSG_SEND_STATE_TAG[r.send_state] || esc(String(r.send_state))) + " <span class='cell-sub'>"
        + (MSG_SEND_STATE_LABEL[r.send_state] || "") + "</span></td>"
        + "<td>" + fmtTime(r.send_time) + "</td>"
        + "</tr>";
    }).join("") || '<tr><td colspan="4"><div class="empty">暂无触达明细（成员发送后回执拉取生成）</div></td></tr>';
    box.innerHTML = "<table class='minitbl'><thead><tr><th>发送成员</th><th>触达目标</th><th>触达状态</th><th>时间</th></tr></thead>"
      + "<tbody>" + rows + "</tbody></table>";
  }catch(e){
    box.innerHTML = '<div class="empty">触达明细加载失败：' + esc(e.message) + "</div>";
  }
}

$("msgdetail-prev").onclick = function(){ if(msgDetailPage > 1){ msgDetailPage--; loadMsgSendResult(); } };
$("msgdetail-next").onclick = function(){ if(msgDetailPage < msgDetailTotalPages){ msgDetailPage++; loadMsgSendResult(); } };

$("btn-msgdetail-refresh").onclick = async function(){
  btnLoading(this, true, "刷新中…");
  try{
    var r = await api("POST", MSG_API + "/" + msgDetailId + "/refresh", {});
    showMsg(r.message || "回执已刷新");
    await renderMsgDetail();
  }catch(e){
    showMsg("刷新失败：" + e.message, "error");
  }finally{
    btnLoading(this, false, "刷新回执");
  }
};

/* 取消任务（确认前）：二次确认后调本地取消 */
async function cancelMsgTask(id){
  if(!window.confirm("确认取消该群发任务？\n注意：企业微信不提供群发撤回接口，若成员已收到提醒请另行通知忽略。")){
    return;
  }
  try{
    var r = await api("POST", MSG_API + "/" + id + "/cancel", {});
    showMsg(r.message || "任务已取消");
    loadMsgTasks();
    if(msgDetailId === id){ await renderMsgDetail(); }
  }catch(e){
    showMsg("取消失败：" + e.message, "error");
  }
}
$("btn-msgdetail-cancel").onclick = function(){ cancelMsgTask(msgDetailId); };

/* ================================================================
   触达运营 · 朋友圈（P-01 列表 / P-02 创建 / P-03 回执）
   交互契约 = docs/moment_design_2026-11-25.md §10（前端唯一依据）；
   字段名与后端 schemas.Moment* 逐字一致（§10.0 字段名绑定），禁止自创别名
   ================================================================ */
var momentPage = 1, momentTotalPages = 1;
var momentDetailId = 0;                  /* 当前详情任务 id */
var momentDetailPage = 1, momentDetailTotalPages = 1;
var momentDetailMemberFilter = "";       /* 送达明细按成员筛选（空=全部） */

/* 六态徽标（§10.1.4；文案/悬停解释逐字取产品重规划 §1.4） */
var MOMENT_STATUS_TAG = {
  submitting: '<span class="tag neutral" title="任务已提交企业微信，正在等待企微创建结果，通常数分钟内完成，无需操作">提交中</span>',
  created:    '<span class="tag warning" title="企微已创建任务，等待执行成员在企业微信客户端确认发表（本地不会替成员发表）">待发表</span>',
  confirming: '<span class="tag primary" title="已有成员发表，仍有成员未确认，系统持续自动跟进回执">发表中</span>',
  done:       '<span class="tag success" title="全部执行成员已发表，回执为最终口径">已完成</span>',
  partial:    '<span class="tag warning" title="超过 24 小时仍有成员未发表，自动跟进已停止；可提醒成员发表后点「刷新回执」">部分完成</span>',
  failed:     '<span class="tag danger" title="企微创建任务失败或超时，请在详情页查看失败原因；修正后可重新创建任务">失败</span>'
};
/* 官方两态发表状态（§10.3.3；publish_status 只有 0/1，禁止复用群发五态） */
var MOMENT_PUBLISH_TAG = {
  0: '<span class="tag neutral">未发表</span>',
  1: '<span class="tag success">已发表</span>'
};
var MOMENT_ATT_TYPE_LABEL = { image: "图片", video: "视频", link: "链接" };
/* 对账叠加告警徽标（§10.1.5；tooltip 逐字取产品重规划 §1.4） */
var MOMENT_SUSPICIOUS_BADGE =
  '<span class="tag danger" title="该任务在企微发表记录中暂未查到，可能仍在创建中或已在企微侧删除，请稍后对账或联系管理员排查" '
  + 'style="margin-top:4px;display:inline-block">企微侧未查到</span>';
/* 官方限制常量（与后端 moment_contracts 同源数值，前端第一道拦截） */
var MOMENT_TEXT_CHAR_LIMIT = 2000, MOMENT_TEXT_BYTE_LIMIT = 4000;
var MOMENT_IMAGE_LIMIT = 9, MOMENT_SENDER_LIMIT = 100, MOMENT_TAG_LIMIT = 100;
var MOMENT_UPLOAD_MAX_BYTES = 10 * 1024 * 1024;
var MOMENT_MEDIA_TTL_SECONDS = 3 * 86400;

function canCreateMoment(){
  return !!(ME && ME.perms && ME.perms.indexOf("wecom:moment:create") >= 0);
}

/* ---------- 列表（P-01，§10.1；feat/moment-alert-dashboard：详情数据进主列表 + 门店筛选） ---------- */
var momentStoreOptionsLoaded = false;
async function fillMomentStoreOptions(){
  /* 门店下拉 scope 感知填充（选项来自 groups/store-options，后端按可见域裁剪；
     门店口径 = 执行成员归属门店；DEPT 档单门店锁死本门店，交互约束同统计页） */
  if(momentStoreOptionsLoaded) return;
  try{
    var data = await api("GET", GROUP_API + "/store-options?for_menu=1");
    var sel = $("moment-store");
    sel.innerHTML = '<option value="">全部门店</option>';
    (data.items || []).forEach(function(s){
      var op = document.createElement("option");
      op.value = s.dept_id;
      op.textContent = s.name;
      sel.appendChild(op);
    });
    momentStoreOptionsLoaded = true;
  }catch(e){
    console.warn("moment store-options failed:", e);   /* 下拉加载失败静默（不阻塞列表） */
  }
}

async function loadMoments(p){
  if(p !== undefined) momentPage = p;
  fillMomentStoreOptions();   /* fire-and-forget：首次进页填充门店下拉 */
  var url = MOMENT_API + "?page=" + momentPage + "&page_size=10";
  var kw = $("moment-kw").value.trim();
  if(kw) url += "&keyword=" + encodeURIComponent(kw);
  var st = $("moment-status").value;
  if(st) url += "&status=" + st;
  var sid = $("moment-store").value;
  if(sid) url += "&store_dept_id=" + encodeURIComponent(sid);
  var d1 = $("moment-date-start").value;
  if(d1) url += "&create_time_start=" + d1;
  var d2 = $("moment-date-end").value;
  if(d2) url += "&create_time_end=" + d2;
  try{
    var data = await api("GET", url);
    momentTotalPages = Math.max(1, Math.ceil(data.total / 10));
    if(momentPage > momentTotalPages){ momentPage = momentTotalPages; return loadMoments(); }
    $("moment-total").textContent = "共 " + data.total + " 条";
    $("moment-cur").textContent = momentPage + " / " + momentTotalPages;
    $("moment-prev").disabled = momentPage <= 1;
    $("moment-next").disabled = momentPage >= momentTotalPages;
    renderMomentSummary(data.summary);
    renderMomentRows(data.items || []);
    applyMomentPermButtons();
    return true;
  }catch(e){
    /* §10.4 列表 E3 错误降级矩阵 */
    var box = $("tb-moment");
    if(e.status === 403){
      box.innerHTML = '<tr><td colspan="10"><div class="empty">无朋友圈查看权限（wecom:moment:read），请联系管理员</div></td></tr>';
    }else if(e.status === 502){
      box.innerHTML = '<tr><td colspan="10"><div class="empty">加载失败：企微接口暂不可用，请稍后点『刷新』重试</div></td></tr>';
    }else{
      box.innerHTML = '<tr><td colspan="10"><div class="empty">加载失败：网络异常，请检查连接后重试</div></td></tr>';
    }
    return false;
  }
}

/* 看板汇总条（整个筛选结果集聚合；旧后端无 summary 字段时静默隐藏） */
function renderMomentSummary(s){
  var box = $("moment-summary");
  if(!s){ box.textContent = ""; return; }
  var html = "筛选结果汇总：任务 <b>" + (s.total || 0) + "</b> 个 · 已发表成员 <b>"
    + (s.published_members || 0) + "</b> 人次 · 未发表 <b>" + (s.unpublished_members || 0)
    + "</b> 人次 · 送达客户 <b>" + (s.touched_customers || 0) + "</b> 人次";
  /* 门店日报聚合（feat/moment-store-daily，20261201a）：旧后端无字段时静默隐藏 */
  if(s.publish_rate != null) html += " · 平均发表率 <b>" + s.publish_rate + "%</b>";
  if(s.deliver_rate != null) html += " · 送达率 <b>" + s.deliver_rate + "%</b>"
    + "（" + esc(String(s.window_start || "")) + " ~ " + esc(String(s.window_end || "")) + "）";
  if(s.reach_change_pct != null){
    var up = s.reach_change_pct >= 0;
    html += " · 日均触达较前等长窗口 <b style='color:" + (up ? "var(--success-text)" : "var(--danger-text)") + "'>"
      + (up ? "↑" : "↓") + Math.abs(s.reach_change_pct) + "%</b>";
  }
  if(s.alert_count != null && s.alert_count > 0){
    html += " · <span style='color:var(--warning)'>⚠ 命中预警 " + s.alert_count + " 条</span>";
    /* 按规则分解（§5.3：「送达率偏低 2 · 触达骤降 1」；旧后端无字段时静默隐藏） */
    var bd = s.alert_breakdown || {};
    var bdLabels = { deliver_rate_low: "送达率偏低", reach_drop: "触达骤降", reach_spike: "触达大增", publish_low: "发表率偏低" };
    var bdParts = Object.keys(bd).map(function(rc){
      return (bdLabels[rc] || rc) + " " + bd[rc];
    });
    if(bdParts.length) html += "<span class='cell-sub'>（" + esc(bdParts.join(" · ")) + "）</span>";
  }
  box.innerHTML = html;
}

function renderMomentRows(rows){
  var tb = $("tb-moment");
  window.__momentRows = rows;
  if(!rows.length){
    tb.innerHTML = '<tr><td colspan="10"><div class="empty">暂无朋友圈任务——点击右上角「新建朋友圈」创建（需朋友圈创建权限）</div></td></tr>';
    return;
  }
  tb.innerHTML = rows.map(function(t, i){
    var ops = "<button class='tbtn' data-mdetail='" + i + "'>详情</button>";   /* 无取消：企微无撤回接口（§8 #12） */
    var statusCell = (MOMENT_STATUS_TAG[t.status] || esc(t.status))
      + (t.status === "failed" && t.fail_errcode != null
        ? " <span class='cell-sub'>errcode " + esc(String(t.fail_errcode)) + "</span>" : "");
    var nameCell = "<div class='cell-main'>" + esc(t.task_name) + "</div>"
      + (t.has_alert ? ' <span style="color:var(--warning)" title="命中预警（详见门店日报页）">⚠</span>' : "")
      + (t.suspicious_empty ? " " + MOMENT_SUSPICIOUS_BADGE : "");
    /* 详情数据进主列表（feat/moment-alert-dashboard）：成员(已发表/发表率) + 送达客户 + 门店列 */
    var memberCell = t.sender_count
      ? t.sender_count + "（" + (t.published_members || 0)
        + (t.publish_rate != null ? "，" + t.publish_rate + "%" : "") + "）"
      : "0";
    var storeCell = (t.store_names && t.store_names.length)
      ? esc(t.store_names.join("、")) : "—";
    return "<tr>"
      + "<td>" + nameCell + "</td>"
      + "<td>" + (t.text_summary ? esc(t.text_summary) : "—") + "</td>"
      + "<td>" + storeCell + "</td>"
      + "<td>" + memberCell + "</td>"
      + "<td>" + (t.touched_customers || 0) + "</td>"
      + "<td>" + esc(t.visible_scope || "—") + "</td>"
      + "<td>" + statusCell + "</td>"
      + "<td>" + esc(t.creator_name || "-") + "</td>"
      + "<td>" + fmtTime(t.create_time) + "</td>"
      + "<td>" + ops + "</td>"
      + "</tr>";
  }).join("");
  Array.prototype.forEach.call(tb.querySelectorAll("[data-mdetail]"), function(b){
    b.onclick = function(){ openMomentDetail(window.__momentRows[parseInt(b.dataset.mdetail, 10)].id); };
  });
}

/* 权限显隐（§10.5）：无 create → 新建/对账按钮隐藏 */
function applyMomentPermButtons(){
  var has = canCreateMoment();
  $("btn-moment-new").style.display = has ? "" : "none";
  $("btn-moment-sync").style.display = has ? "" : "none";
}

$("btn-moment-search").onclick = function(){ momentPage = 1; loadMoments(); };
/* 按月筛选：选中月份自动填充创建起止日期并触发朋友圈查询 */
buildMonthOptions($("moment-month"));
$("moment-month").onchange = function(){ applyMonthRange(this.value, "moment-date-start", "moment-date-end", false); if(this.value){ momentPage = 1; loadMoments(); } };
$("moment-kw").addEventListener("keydown", function(e){ if(e.key === "Enter"){ momentPage = 1; loadMoments(); } });
$("btn-moment-reset").onclick = function(){
  $("moment-kw").value = ""; $("moment-status").value = ""; $("moment-store").value = "";
  $("moment-date-start").value = ""; $("moment-date-end").value = ""; $("moment-month").value = "";
  momentPage = 1; loadMoments(); showMsg("筛选条件已重置");
};
$("moment-prev").onclick = function(){ if(momentPage > 1){ momentPage--; loadMoments(); } };
$("moment-next").onclick = function(){ if(momentPage < momentTotalPages){ momentPage++; loadMoments(); } };
$("btn-moment-refresh").onclick = function(){ loadMoments(); };

/* ================================================================
   朋友圈数据预警区块（feat/moment-alert-dashboard）
   口径 = WorkBuddy 朋友圈日报定时任务三规则的本地数据代理：
   publish_low 发表率偏低 / reach_drop 触达骤降 / reach_spike 触达大增
   ================================================================ */
var MOMENT_ALERT_RULE_TAG = {
  publish_low: '<span class="tag warning" title="任务已发表成员占比低于 70%（需已有成员发表），常见原因：成员未在企微客户端确认发表或可见范围圈定过大">发表率偏低</span>',
  reach_drop:  '<span class="tag danger" title="门店当日送达客户人次仅为前 7 个有数据日均值的 40% 以下（跌幅超 60%），通常为当日无企业任务或投放暂停">触达骤降</span>',
  reach_spike: '<span class="tag primary" title="门店当日送达客户人次达到前 7 个有数据日均值的 4 倍以上（涨超 300%），出现集中投放">触达大增</span>'
};
var momentAlertPage = 1, momentAlertTotalPages = 1;

async function loadMomentAlerts(p){
  if(p !== undefined) momentAlertPage = p;
  var url = MOMENT_API + "/alerts?page=" + momentAlertPage + "&page_size=10";
  var rc = $("moment-alert-rule").value;
  if(rc) url += "&rule_code=" + rc;
  var kw = $("moment-alert-kw").value.trim();
  if(kw) url += "&keyword=" + encodeURIComponent(kw);
  var ad = $("moment-alert-date").value;
  if(ad) url += "&alert_date=" + ad;
  try{
    var data = await api("GET", url);
    momentAlertTotalPages = Math.max(1, Math.ceil(data.total / 10));
    if(momentAlertPage > momentAlertTotalPages){ momentAlertPage = momentAlertTotalPages; return loadMomentAlerts(); }
    $("moment-alert-total").textContent = "共 " + data.total + " 条";
    $("moment-alert-cur").textContent = momentAlertPage + " / " + momentAlertTotalPages;
    $("moment-alert-prev").disabled = momentAlertPage <= 1;
    $("moment-alert-next").disabled = momentAlertPage >= momentAlertTotalPages;
    var s = data.summary || {};
    /* 2026-12-07：朋友圈预警只做事后提醒，不做处置流转（无认领/处理/忽略） */
    $("moment-alert-summary").textContent = "预警汇总：共 " + (s.total || 0)
      + " 条（发表率偏低 " + ((s.by_rule || {}).publish_low || 0)
      + " / 触达骤降 " + ((s.by_rule || {}).reach_drop || 0)
      + " / 触达大增 " + ((s.by_rule || {}).reach_spike || 0) + "）";
    renderMomentAlertRows(data.items || []);
  }catch(e){
    var box = $("tb-moment-alert");
    if(e.status === 403){
      box.innerHTML = '<tr><td colspan="6"><div class="empty">无朋友圈查看权限（wecom:moment:read），请联系管理员</div></td></tr>';
    }else{
      box.innerHTML = '<tr><td colspan="6"><div class="empty">预警加载失败：网络异常，请稍后重试</div></td></tr>';
    }
    $("moment-alert-summary").textContent = "";
  }
}

function renderMomentAlertRows(rows){
  var tb = $("tb-moment-alert");
  if(!rows.length){
    tb.innerHTML = '<tr><td colspan="4"><div class="empty">暂无预警记录——门店触达平稳，无发表率异常（每日 08:50 自动评估）</div></td></tr>';
    return;
  }
  /* 2026-12-07：去除处置判断——只展示「是什么异常」，不提供认领/处理/忽略流转 */
  tb.innerHTML = rows.map(function(a){
    var dimCell = a.moment_task_id
      ? "<div class='cell-main'>任务</div><div class='cell-sub'>" + esc(a.task_name || ("-#" + a.moment_task_id)) + "</div>"
      : "<div class='cell-main'>" + esc(a.store_name || "-") + "</div>";
    return "<tr>"
      + "<td>" + esc(String(a.alert_date || "")) + "</td>"
      + "<td>" + (MOMENT_ALERT_RULE_TAG[a.rule_code] || esc(a.rule_name || a.rule_code)) + "</td>"
      + "<td>" + dimCell + "</td>"
      + "<td><div class='cell-sub'>" + esc(a.detail || "") + "</div></td>"
      + "</tr>";
  }).join("");
}

/* V1.05：ackMomentAlert 已由共用处置弹层（openAlertDisp）替代 */

async function evaluateMomentAlerts(){
  if(!canCreateMoment()){ showMsg("无朋友圈创建权限", "error"); return; }
  var btn = $("btn-moment-alert-eval");
  try{
    btnLoading(btn, true, "评估中…");
    var r = await api("POST", MOMENT_API + "/evaluate-alerts", {});
    showMsg(r.message || "评估完成");
    momentAlertPage = 1;
    loadMomentAlerts();
  }catch(e){
    showMsg(e.message || "评估失败", "error");
  }finally{
    btnLoading(btn, false);
  }
}

$("btn-moment-alert-eval").onclick = evaluateMomentAlerts;
$("btn-moment-alert-refresh").onclick = function(){ loadMomentAlerts(); };
$("btn-moment-alert-search").onclick = function(){ momentAlertPage = 1; loadMomentAlerts(); };
$("btn-moment-alert-reset").onclick = function(){
  $("moment-alert-rule").value = "";
  $("moment-alert-kw").value = ""; $("moment-alert-date").value = "";
  momentAlertPage = 1; loadMomentAlerts(); showMsg("预警筛选条件已重置");
};
$("moment-alert-kw").addEventListener("keydown", function(e){ if(e.key === "Enter"){ momentAlertPage = 1; loadMomentAlerts(); } });
$("moment-alert-prev").onclick = function(){ if(momentAlertPage > 1){ momentAlertPage--; loadMomentAlerts(); } };
$("moment-alert-next").onclick = function(){ if(momentAlertPage < momentAlertTotalPages){ momentAlertPage++; loadMomentAlerts(); } };

/* 列表同步（E7；对账 + 导入企微侧历史发表；auto=true 为进页 fire-and-forget，§10.1.3/§10.4） */
async function syncMomentList(auto){
  if(!canCreateMoment()){ if(!auto) showMsg("无朋友圈创建权限", "error"); return; }
  var btn = $("btn-moment-sync");
  try{
    if(!auto) btnLoading(btn, true, "同步中…");
    var r = await api("POST", MOMENT_API + "/sync-list", {import_missing: true});
    if(!auto){
      showMsg((r.message || "同步完成") + "（拉取 " + r.fetched + " 条 / 匹配 " + r.matched
        + (r.imported ? " / 新导入 " + r.imported : "")
        + " / 本地未匹配 " + r.missing + " / 企微侧未查到 " + r.suspicious_empty + "）");
      momentPage = 1;
      loadMoments();
    }
  }catch(e){
    if(auto){
      if(e.status === 502){
        showMsg("同步失败：企微朋友圈接口返回结构无法识别，已拒绝按空结果处理", "error");
      }else{
        console.warn("moment sync-list failed:", e);   /* 网络失败静默（fire-and-forget） */
      }
    }else{
      if(e.status === 409){ showMsg("同步失败：请求过于频繁，请稍后重试", "error"); }
      else{ showMsg("同步失败：" + e.message, "error"); }
    }
  }finally{
    if(!auto) btnLoading(btn, false, "同步");
  }
}
$("btn-moment-sync").onclick = function(){ syncMomentList(false); };

$("btn-moment-new").onclick = function(){
  if(!canCreateMoment()){ showMsg("无朋友圈创建权限", "error"); return; }   /* 渲染时序双保险 */
  openMomentModal();
  openModal("m-newmoment");
};

/* ---------- 新建弹窗（P-02，§10.2 单页表单） ---------- */
var momentNewAtts = { images: [], video: null, linkCover: null };   /* 素材暂存：仅 media_id 与元数据，不存 base64 */
var momentTagLibItems = [];    /* 标签候选（type=1 企业标签，status=1） */

function momentAttType(){
  var radios = document.getElementsByName("momentnew-atttype");
  for(var i = 0; i < radios.length; i++){ if(radios[i].checked) return radios[i].value; }
  return "none";
}
function checkMomentAttType(v){
  Array.prototype.forEach.call(document.getElementsByName("momentnew-atttype"), function(r){
    r.checked = (r.value === v);
  });
}

function parseMomentSenderLines(){
  return $("momentnew-senders").value.split(/\r?\n/).map(function(s){ return s.trim(); })
    .filter(function(s){ return s.length > 0; });
}
function getMomentSelectedTags(){
  var out = [];
  Array.prototype.forEach.call($("momentnew-tags").querySelectorAll("input:checked"), function(cb){
    out.push(cb.dataset.tid);
  });
  return out;
}

/* 文案实时计数（§10.2.2：TextEncoder 字节计数，无新依赖） */
function updateMomentTextCount(){
  var text = $("momentnew-text").value;
  var bytes = new TextEncoder().encode(text).length;
  $("momentnew-text-count").textContent = text.length + " 字 / " + bytes + " 字节";
}
$("momentnew-text").addEventListener("input", function(){ updateMomentTextCount(); renderMomentPreview(); });
$("momentnew-senders").addEventListener("input", renderMomentPreview);

function openMomentModal(){
  $("momentnew-name").value = "";
  $("momentnew-text").value = "";
  updateMomentTextCount();
  $("momentnew-link-title").value = "";
  $("momentnew-link-url").value = "";
  momentNewAtts = { images: [], video: null, linkCover: null };
  momentLastAttType = "none";
  checkMomentAttType("none");
  renderMomentTypeRows();
  renderMomentAtts();
  loadMomentTagChips();
  renderMomentPreview();
}

/* 附件类型切换（§10.2.1：已有其他类型素材时确认后清空） */
var momentLastAttType = "none";
Array.prototype.forEach.call(document.getElementsByName("momentnew-atttype"), function(r){
  r.addEventListener("change", function(){
    if(!r.checked) return;
    var target = r.value;
    /* 已有素材只可能属于上一个类型（切换即清空）——切到不同类型需确认 */
    var hasItems = !!(momentNewAtts.images.length || momentNewAtts.video || momentNewAtts.linkCover);
    if(hasItems && target !== momentLastAttType){
      if(!window.confirm("切换附件类型将清空已上传的其他类型素材，确认切换？")){
        checkMomentAttType(momentLastAttType);
        return;
      }
      momentNewAtts = { images: [], video: null, linkCover: null };
      $("momentnew-link-title").value = "";
      $("momentnew-link-url").value = "";
    }
    momentLastAttType = target;
    renderMomentTypeRows();
    renderMomentAtts();
  });
});

function renderMomentTypeRows(){
  var t = momentAttType();
  $("momentnew-image-row").style.display = (t === "image") ? "" : "none";
  $("momentnew-video-row").style.display = (t === "video") ? "" : "none";
  $("momentnew-link-row").style.display = (t === "link") ? "" : "none";
}

/* 已上传素材列表（§10.2.3 .att-item：文件名 · 大小 · media_id 尾 8 位 · 过期时间 · 移除） */
function renderMomentAtts(){
  var t = momentAttType();
  var items = [];
  if(t === "image") items = momentNewAtts.images;
  else if(t === "video" && momentNewAtts.video) items = [momentNewAtts.video];
  else if(t === "link" && momentNewAtts.linkCover) items = [momentNewAtts.linkCover];
  var box = $("momentnew-attlist");
  $("momentnew-attlist-row").style.display = (t !== "none") ? "" : "none";
  if(!items.length){
    box.innerHTML = t === "none" ? "" : '<div class="tip" style="margin:0">尚未上传素材</div>';
    return;
  }
  box.innerHTML = items.map(function(a, i){
    var expireAt = a.created_at ? fmtTime((a.created_at + MOMENT_MEDIA_TTL_SECONDS) * 1000) : "—";
    return '<div class="att-item">'
      + "<span class='nm' title=\"" + esc(a.filename) + "\">" + esc(a.filename) + "</span>"
      + "<span class='ms'>" + esc(momentFmtSize(a.size)) + "</span>"
      + "<span class='ms'>已上传 media_id 尾 8 位：" + esc(String(a.media_id || "").slice(-8)) + "</span>"
      + "<span class='ms'>3 天有效，将于 " + expireAt + " 过期</span>"
      + "<button type='button' class='tbtn danger' data-rmatt='" + i + "'>移除</button>"
      + "</div>";
  }).join("");
  Array.prototype.forEach.call(box.querySelectorAll("[data-rmatt]"), function(b){
    b.onclick = function(){
      var idx = parseInt(b.dataset.rmatt, 10);
      var tt = momentAttType();
      if(tt === "image") momentNewAtts.images.splice(idx, 1);
      else if(tt === "video") momentNewAtts.video = null;
      else momentNewAtts.linkCover = null;
      renderMomentAtts();
    };
  });
}

function momentFmtSize(n){
  if(!n && n !== 0) return "—";
  if(n >= 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + "MB";
  if(n >= 1024) return (n / 1024).toFixed(0) + "KB";
  return n + "B";
}

/* 图片像素校验（§10.2.3：长边 ≤10800px、短边 ≤1080px） */
function validateMomentImageFile(file){
  return new Promise(function(resolve){
    var ext = (file.name.split(".").pop() || "").toLowerCase();
    if(["jpg", "jpeg", "png"].indexOf(ext) < 0){ resolve("仅支持 JPG/PNG 图片"); return; }
    if(file.size > MOMENT_UPLOAD_MAX_BYTES){ resolve("图片超过 10MB 上限"); return; }
    var url = URL.createObjectURL(file);
    var img = new Image();
    img.onload = function(){
      URL.revokeObjectURL(url);
      var long = Math.max(img.naturalWidth, img.naturalHeight);
      var short = Math.min(img.naturalWidth, img.naturalHeight);
      if(long > 10800 || short > 1080){ resolve("图片像素超出企微限制（长边≤10800、短边≤1080）"); return; }
      resolve(null);
    };
    img.onerror = function(){ URL.revokeObjectURL(url); resolve("图片文件无法解析，请更换文件"); };
    img.src = url;
  });
}

/* 视频时长校验（§10.2.3：≤30 秒） */
function validateMomentVideoFile(file){
  return new Promise(function(resolve){
    var ext = (file.name.split(".").pop() || "").toLowerCase();
    if(ext !== "mp4"){ resolve("仅支持 MP4 视频"); return; }
    if(file.size > MOMENT_UPLOAD_MAX_BYTES){ resolve("视频超过 10MB 上限"); return; }
    var url = URL.createObjectURL(file);
    var v = document.createElement("video");
    v.preload = "metadata";
    v.onloadedmetadata = function(){
      URL.revokeObjectURL(url);
      if(v.duration > 30){ resolve("视频超出 30 秒上限"); return; }
      resolve(null);
    };
    v.onerror = function(){ URL.revokeObjectURL(url); resolve("视频文件无法解析，请更换文件"); };
    v.src = url;
  });
}

/* 素材上传（E1，§10.2.4：FileReader → base64 → POST /upload；media_id 3 天有效） */
async function uploadMomentAttachment(file, mediaType){
  var dataUrl = await new Promise(function(resolve, reject){
    var fr = new FileReader();
    fr.onload = function(){ resolve(fr.result); };
    fr.onerror = function(){ reject(new Error("素材文件读取失败")); };
    fr.readAsDataURL(file);
  });
  var idx = String(dataUrl).indexOf("base64,");
  if(idx < 0) throw new Error("素材文件读取失败");
  return await api("POST", MOMENT_API + "/upload", {
    media_type: mediaType,
    filename: file.name,
    content_type: file.type || null,
    content_base64: String(dataUrl).slice(idx + 7)
  });
}

/* 上传错误降级（§10.4 上传 E1 行） */
function momentUploadErrorText(e){
  if(e.status === 403) return "无朋友圈创建权限";
  if(e.status === 422) return e.message;
  if(e.status === 502) return "企微素材接口暂不可用";
  return "网络异常，请重试";
}

/* 图片选择（≤9 张逐个校验上传） */
$("momentnew-image-file").addEventListener("change", async function(){
  var files = Array.prototype.slice.call(this.files || []);
  this.value = "";
  var btn = $("btn-momentnew-image");
  btnLoading(btn, true, "上传中…");
  try{
    for(var i = 0; i < files.length; i++){
      if(momentNewAtts.images.length >= MOMENT_IMAGE_LIMIT){
        showMsg("图片最多 " + MOMENT_IMAGE_LIMIT + " 张", "error"); break;
      }
      var err = await validateMomentImageFile(files[i]);
      if(err){ showMsg(err, "error"); continue; }
      try{
        var r = await uploadMomentAttachment(files[i], "image");
        momentNewAtts.images.push({ media_id: r.media_id, created_at: r.created_at, filename: files[i].name, size: files[i].size });
        renderMomentAtts();
      }catch(e){
        showMsg("上传失败：" + momentUploadErrorText(e), "error");
      }
    }
  }finally{
    btnLoading(btn, false, "+ 添加图片");
  }
});
$("btn-momentnew-image").onclick = function(){ $("momentnew-image-file").click(); };

/* 视频选择（仅 1 个） */
$("momentnew-video-file").addEventListener("change", async function(){
  var files = Array.prototype.slice.call(this.files || []);
  this.value = "";
  if(!files.length) return;
  if(momentNewAtts.video){ showMsg("视频仅 1 个", "error"); return; }
  var btn = $("btn-momentnew-video");
  btnLoading(btn, true, "上传中…");
  try{
    var err = await validateMomentVideoFile(files[0]);
    if(err){ showMsg(err, "error"); return; }
    try{
      var r = await uploadMomentAttachment(files[0], "video");
      momentNewAtts.video = { media_id: r.media_id, created_at: r.created_at, filename: files[0].name, size: files[0].size };
      renderMomentAtts();
    }catch(e){
      showMsg("上传失败：" + momentUploadErrorText(e), "error");
    }
  }finally{
    btnLoading(btn, false, "+ 添加视频");
  }
});
$("btn-momentnew-video").onclick = function(){ $("momentnew-video-file").click(); };

/* 链接封面图（必填，按 image 上传，§10.2.3/§10.2.4） */
$("momentnew-linkcover-file").addEventListener("change", async function(){
  var files = Array.prototype.slice.call(this.files || []);
  this.value = "";
  if(!files.length) return;
  var btn = $("btn-momentnew-linkcover");
  btnLoading(btn, true, "上传中…");
  try{
    var err = await validateMomentImageFile(files[0]);
    if(err){ showMsg(err, "error"); return; }
    try{
      var r = await uploadMomentAttachment(files[0], "image");
      momentNewAtts.linkCover = { media_id: r.media_id, created_at: r.created_at, filename: files[0].name, size: files[0].size };
      renderMomentAtts();
    }catch(e){
      showMsg("上传失败：" + momentUploadErrorText(e), "error");
    }
  }finally{
    btnLoading(btn, false, "+ 封面图");
  }
});
$("btn-momentnew-linkcover").onclick = function(){ $("momentnew-linkcover-file").click(); };

/* 可见标签 chips（§10.2.1：复用 fetchTagCandidates/打标签 chip 模式，仅 type=1 status=1） */
async function loadMomentTagChips(){
  var box = $("momentnew-tags");
  try{
    var lib = await fetchTagCandidates();
    momentTagLibItems = (lib.items || []).filter(function(t){ return t.status === 1; });
  }catch(e){
    momentTagLibItems = [];
  }
  if(!momentTagLibItems.length){
    box.innerHTML = '<div class="tip" style="margin:0">企业标签库为空——请先在「企业标签库」页同步（不选=公开）</div>';
    return;
  }
  var groups = {};
  momentTagLibItems.forEach(function(t){
    var gk = t.group_id || "__ungrouped";
    groups[gk] = groups[gk] || { name: t.group_name || "未分组", items: [] };
    groups[gk].items.push(t);
  });
  box.innerHTML = Object.keys(groups).map(function(gk){
    var g = groups[gk];
    return '<div class="tag-group"><div class="tg-name">' + esc(g.name) + "</div>"
      + '<div class="chips">'
      + g.items.map(function(t){
          return '<label class="tagpick"><input type="checkbox" data-tid="' + esc(t.tag_id) + '"> ' + esc(t.tag_name) + "</label>";
        }).join("")
      + "</div></div>";
  }).join("");
  Array.prototype.forEach.call(box.querySelectorAll(".tagpick"), function(lb){
    var cb = lb.querySelector("input");
    cb.addEventListener("change", function(){
      lb.classList.toggle("on", cb.checked);
      renderMomentPreview();
    });
  });
}

/* 「谁执行 · 谁可见」预览（§10.2.6：官方四种组合语义，本期强制至少 1 名执行成员） */
function renderMomentPreview(){
  var senders = parseMomentSenderLines();
  var tags = getMomentSelectedTags();
  var box = $("momentnew-preview");
  if(!senders.length){
    box.innerHTML = '<span style="color:var(--danger)">请至少选择 1 名执行成员</span>';
    return;
  }
  var html;
  if(tags.length){
    html = "将发表到 <b>" + senders.length + "</b> 名执行成员的客户朋友圈（<b>" + tags.length
      + "</b> 个标签客户：指定执行者 × 指定标签客户）";
    var names = tags.map(function(tid){
      var hit = null;
      momentTagLibItems.forEach(function(t){ if(t.tag_id === tid) hit = t; });
      return hit ? hit.tag_name : tid;
    });
    html += "<div style='margin-top:4px;font-size:12px;color:var(--text-3)'>" + tags.length + " 个标签："
      + esc(names.join("、")) + "</div>";
  }else{
    html = "将发表到 <b>" + senders.length + "</b> 名执行成员的客户的可见朋友圈（执行者的全部客户）";
  }
  box.innerHTML = html;
}

/* 提交载荷（§10.2.7：字段逐字 = 后端 MomentTaskCreateRequest，前端不增删字段） */
function buildMomentCreatePayload(){
  var payload = {
    task_name: $("momentnew-name").value.trim() || null,
    text: $("momentnew-text").value.trim() || null,
    sender_userids: parseMomentSenderLines(),
    visible_tag_list: getMomentSelectedTags()
  };
  var t = momentAttType();
  if(t === "image" && momentNewAtts.images.length){
    payload.attachments = momentNewAtts.images.map(function(a){
      return { msgtype: "image", media_id: a.media_id, created_at: a.created_at };
    });
  }else if(t === "video" && momentNewAtts.video){
    payload.attachments = [{ msgtype: "video", media_id: momentNewAtts.video.media_id, created_at: momentNewAtts.video.created_at }];
  }else if(t === "link" && momentNewAtts.linkCover){
    payload.attachments = [{
      msgtype: "link",
      media_id: momentNewAtts.linkCover.media_id,
      title: $("momentnew-link-title").value.trim(),
      url: $("momentnew-link-url").value.trim(),
      created_at: momentNewAtts.linkCover.created_at
    }];
  }
  return payload;
}

/* 提交前校验清单（§10.2.7：全部通过才发请求） */
function validateMomentCreate(){
  var text = $("momentnew-text").value.trim();
  var bytes = new TextEncoder().encode($("momentnew-text").value).length;
  var t = momentAttType();
  var atts = (t === "image") ? momentNewAtts.images
    : (t === "video") ? (momentNewAtts.video ? [momentNewAtts.video] : [])
    : (t === "link") ? (momentNewAtts.linkCover ? [momentNewAtts.linkCover] : [])
    : [];
  /* ① 任务名兜底（留空取文案前 20 字；两者皆无 → 拦截） */
  if(!$("momentnew-name").value.trim()){
    if(text){ showMsg("任务名留空，已自动取文案前 20 字命名"); }
    else if(!atts.length){ showMsg("请填写任务名（或文案，用于自动取名）", "error"); return false; }
  }
  /* ② 文案上限 */
  if($("momentnew-text").value.length > MOMENT_TEXT_CHAR_LIMIT){
    showMsg("文案超出 " + MOMENT_TEXT_CHAR_LIMIT + " 字上限", "error"); return false;
  }
  if(bytes > MOMENT_TEXT_BYTE_LIMIT){
    showMsg("文案超出 " + MOMENT_TEXT_BYTE_LIMIT + " 字节上限（中文每字 3 字节）", "error"); return false;
  }
  /* ③ 文案与附件不同时空 */
  if(!text && !atts.length){ showMsg("文案与附件至少填写一项", "error"); return false; }
  /* ④ 附件数量（类型互斥由 radio 结构保证） */
  if(t === "image" && atts.length > MOMENT_IMAGE_LIMIT){
    showMsg("图片最多 " + MOMENT_IMAGE_LIMIT + " 张", "error"); return false;
  }
  /* ⑤ link 三必填 */
  if(t === "link"){
    if(!$("momentnew-link-title").value.trim()){ showMsg("请填写链接标题", "error"); return false; }
    var u = $("momentnew-link-url").value.trim();
    if(!u){ showMsg("请填写链接 URL", "error"); return false; }
    if(u.indexOf("http://") !== 0 && u.indexOf("https://") !== 0){ showMsg("链接 URL 须以 http:// 或 https:// 开头", "error"); return false; }
    if(!momentNewAtts.linkCover){ showMsg("链接封面图必填（企微 41006）", "error"); return false; }
  }
  if(t === "video" && !momentNewAtts.video){ showMsg("请上传视频素材", "error"); return false; }
  /* ⑥ 素材 3 天过期（双保险前端侧） */
  var now = Date.now() / 1000;
  for(var i = 0; i < atts.length; i++){
    if(atts[i].created_at && now - atts[i].created_at >= MOMENT_MEDIA_TTL_SECONDS){
      showMsg("素材已过期，请重新上传", "error"); return false;
    }
  }
  /* ⑦ 执行成员 1~100（去重去空） */
  var senders = parseMomentSenderLines();
  if(!senders.length){ showMsg("请至少填写 1 名执行成员", "error"); return false; }
  if(senders.length > MOMENT_SENDER_LIMIT){ showMsg("执行成员最多 " + MOMENT_SENDER_LIMIT + " 人", "error"); return false; }
  var uniq = senders.filter(function(v, i){ return senders.indexOf(v) === i; });
  if(uniq.length !== senders.length){ showMsg("执行成员存在重复，请去重后提交", "error"); return false; }
  /* ⑧ 可见标签 ≤100 */
  if(getMomentSelectedTags().length > MOMENT_TAG_LIMIT){
    showMsg("可见标签最多 " + MOMENT_TAG_LIMIT + " 个", "error"); return false;
  }
  return true;
}

/* 提交（E2；409 固定文案无 force 重试，§10.2.7/§10.4） */
async function submitMomentCreate(){
  if(!validateMomentCreate()) return;
  var btn = $("btn-momentnew-ok");
  btnLoading(btn, true, "提交中…");
  try{
    var r = await api("POST", MOMENT_API, buildMomentCreatePayload());
    showMsg(r.message || "已提交，等待企微创建结果");
    closeModal("m-newmoment");
    momentPage = 1;
    loadMoments();
  }catch(e){
    if(e.status === 409){
      showMsg("企微限制 10 条/分钟且不允许并发创建，请稍后重试", "error");
    }else if(e.status === 403){
      showMsg("无朋友圈创建权限", "error");
    }else if(e.status === 422){
      showMsg(e.message, "error");
    }else if(e.status === 502){
      showMsg("创建失败：企微朋友圈接口暂不可用", "error");
    }else{
      showMsg("提交失败：网络异常，请重试", "error");
    }
  }finally{
    btnLoading(btn, false, "提交");
  }
}
$("btn-momentnew-ok").onclick = submitMomentCreate;

/* ---------- 详情弹窗（P-03，§10.3） ---------- */
async function openMomentDetail(id){
  momentDetailId = id;
  momentDetailPage = 1;
  momentDetailMemberFilter = "";
  await renderMomentDetail();
  openModal("m-momentdetail");
}

async function renderMomentDetail(){
  try{
    var d = await api("GET", MOMENT_API + "/" + momentDetailId);
    window.__momentDetail = d;
    var s = d.stats || {};
    /* 头部（§10.3.2）：任务名 + 状态徽标（+ 企微侧未查到） + 副行 */
    var hd = '<div class="dhd" style="display:flex;align-items:center;gap:10px">'
      + "<span class='avatar' style='width:44px;height:44px;font-size:18px'>圈</span>"
      + "<div><div class='dname' style='font-size:15px;font-weight:600'>" + esc(d.task_name)
      + " " + (MOMENT_STATUS_TAG[d.status] || esc(d.status))
      + (d.suspicious_empty ? " " + MOMENT_SUSPICIOUS_BADGE : "") + "</div>"
      + "<div style='margin-top:6px;font-size:13px;color:var(--text-3)'>"
      + esc(MOMENT_ATT_TYPE_LABEL[d.attachment_type] || "纯文案") + " · "
      + "创建人 " + esc(d.creator_name || "-") + " · " + fmtTime(d.create_time)
      + (d.moment_id ? " · moment_id <span style='word-break:break-all'>" + esc(d.moment_id) + "</span>" : "")
      + "</div></div></div>";
    /* 三要素 statCard ×3（§10.3.2）；md-kpis 走响应式网格，窄屏 2 列 / 1 列 */
    var cards = '<div class="md-kpis" style="margin-top:14px">'
      + statCard("已发表成员", s.published_members + " / " + s.total_members, "人")
      + statCard("送达客户数", s.touched_customers, "个")
      + statCard("未发表成员", s.unpublished_members, "人")
      + "</div>";
    /* 配置区 info-grid */
    var tagIds = d.visible_tag_list || [];
    var scopeText = tagIds.length ? "部分可见·" + tagIds.length + " 个标签" : "公开";
    var cfg = '<div class="info-grid md-cfg" style="margin-top:14px">'
      + "<div style='grid-column:span 3'><div class='tip'>文案</div>"
      + "<div style='font-size:13px;white-space:pre-wrap'>" + (d.text ? esc(d.text) : "—") + "</div></div>"
      + "<div><div class='tip'>附件</div><div style='font-size:13px'>"
      + ((d.attachments || []).length ? esc(String(d.attachments.length)) + " 个（"
        + (d.attachments || []).map(function(a){ return MOMENT_ATT_TYPE_LABEL[a.msgtype] || a.msgtype; }).join("、") + "）" : "—")
      + "</div></div>"
      + "<div><div class='tip'>可见范围</div><div style='font-size:13px;word-break:break-all'>" + esc(scopeText)
      + (tagIds.length ? "<div class='cell-sub'>" + esc(tagIds.join("、")) + "</div>" : "") + "</div></div>"
      + "<div><div class='tip'>企微发表时间</div><div style='font-size:13px'>" + fmtTime(d.wecom_create_time) + "</div></div>"
      + (d.status === "submitting" && d.jobid
        ? "<div style='grid-column:span 3'><div class='tip'>jobid（异步创建任务 id，24 小时内有效）</div>"
          + "<div style='font-size:13px;word-break:break-all'>" + esc(d.jobid) + "</div></div>"
        : "")
      + "</div>";
    /* 告警区（§10.3.2 alert warn：失败 errcode / invalid_* 官方快照拍平列表） */
    if(d.fail_errcode != null || d.fail_errmsg){
      cfg += '<div class="alert warn" style="margin-top:10px"><svg class="ico"><use href="#i-warn"/></svg>'
        + "企微创建失败：errcode=" + esc(String(d.fail_errcode)) + " " + esc(d.fail_errmsg || "") + "</div>";
    }
    if(d.invalid_sender_list && d.invalid_sender_list.length){
      cfg += '<div class="alert warn" style="margin-top:10px"><svg class="ico"><use href="#i-warn"/></svg>'
        + "企微返回部分执行成员无效：" + d.invalid_sender_list.map(function(u){ return esc(maskEuid(u)); }).join("、") + "</div>";
    }
    if(d.invalid_external_contact_list && d.invalid_external_contact_list.length){
      cfg += '<div class="alert warn" style="margin-top:10px"><svg class="ico"><use href="#i-warn"/></svg>'
        + "企微返回部分可见标签无效：" + d.invalid_external_contact_list.map(function(t){ return esc(t); }).join("、") + "</div>";
    }
    /* 状态提示（§10.3.2 alert info） */
    var infoMap = {
      submitting: "任务已提交企业微信，正在等待企微创建结果（jobid 24 小时内有效）",
      created: "企微已创建，等待执行成员在企业微信客户端确认发表（本地不会替成员发表）",
      partial: "超过 24 小时仍有成员未发表，自动跟进已停止；提醒成员发表后可点『刷新回执』"
    };
    if(infoMap[d.status]){
      cfg += '<div class="alert info" style="margin-top:10px"><svg class="ico"><use href="#i-info"/></svg>' + esc(infoMap[d.status]) + "</div>";
    }
    /* 关联预警记录（§5.3 抽屉展示；任务级规则命中此任务时非空） */
    var talerts = d.alerts || [];
    if(talerts.length){
      cfg += '<div style="margin-top:14px"><div class="tip" style="margin-bottom:6px">命中预警（'
        + talerts.length + " 条，详见门店日报页/数据预警区块）</div>"
        + "<table class='minitbl'><thead><tr><th>数据日期</th><th>规则</th><th>触发值 / 基线</th><th>状态</th></tr></thead><tbody>"
        + talerts.map(function(a){
          return "<tr><td>" + esc(String(a.alert_date || "")) + "</td>"
            + "<td>" + (MOMENT_ALERT_RULE_TAG[a.rule_code] || '<span class="tag warning">' + esc(a.rule_name || a.rule_code) + "</span>") + "</td>"
            + "<td>" + fmtNum(a.hit_value) + (a.baseline_value != null ? " / " + fmtNum(a.baseline_value) : "") + "</td>"
            + "<td>" + (a.status === 1 ? '<span class="tag success">已处理</span>' : '<span class="tag danger">未处理</span>') + "</td></tr>";
        }).join("") + "</tbody></table></div>";
    }
    /* 成员状态表（§10.3.3：publish_status 官方两态，禁复用群发五态） */
    var memberRows = (d.members || []).map(function(m){
      return "<tr>"
        + "<td>" + (m.member_name ? esc(m.member_name) + "（" : "")
        + "<span style='color:var(--text-3)'>" + esc(maskEuid(m.member_userid)) + "</span>"
        + (m.member_name ? "）" : "") + "</td>"
        + "<td>" + (MOMENT_PUBLISH_TAG[m.publish_status] || esc(String(m.publish_status))) + "</td>"
        + "<td>" + m.touch_count + "</td>"
        + "<td>" + fmtTime(m.sync_time) + "</td>"
        + "</tr>";
    }).join("") || '<tr><td colspan="4"><div class="empty">暂无成员回执（任务刚创建或未开始轮询，可点击『刷新回执』）</div></td></tr>';
    var memberPane = '<div style="margin-top:16px"><div class="tip" style="margin-bottom:6px">发送成员状态（'
      + (d.members || []).length + " / " + s.total_members + " 已回执）</div>"
      + "<table class='minitbl'><thead><tr><th>成员</th><th>发表状态</th><th>送达数</th><th>回执同步时间</th></tr></thead>"
      + "<tbody>" + memberRows + "</tbody></table></div>";
    /* 送达明细容器（§10.3.4：成员筛选下拉 + 分页体） */
    var memberOpts = '<option value="">全部成员</option>'
      + (d.members || []).map(function(m){
          return '<option value="' + esc(m.member_userid) + '">'
            + esc(m.member_name || m.member_userid) + "（" + esc(maskEuid(m.member_userid)) + "）</option>";
        }).join("");
    var detailPane = '<div style="margin-top:16px;display:flex;align-items:center;gap:10px;flex-wrap:wrap">'
      + '<div class="tip" style="margin:0">送达明细</div>'
      + '<select class="sel w160" id="momentdetail-member">' + memberOpts + "</select>"
      + '<span class="tip" style="margin:0">按执行成员筛选</span></div>'
      + '<div id="moment-sendresult-body" style="margin-top:8px"><div class="empty">加载中…</div></div>';
    $("moment-detail-body").innerHTML = hd + cards + cfg + memberPane + detailPane;
    /* 刷新按钮显隐（§10.3.5：submitting/created/confirming/partial 显示；done/failed 终态隐藏） */
    $("btn-momentdetail-refresh").style.display =
      (["submitting", "created", "confirming", "partial"].indexOf(d.status) >= 0) ? "" : "none";
    var selM = $("momentdetail-member");
    if(selM){ selM.value = momentDetailMemberFilter || ""; selM.onchange = function(){ momentDetailMemberFilter = this.value; momentDetailPage = 1; loadMomentSendResult(); }; }
    await loadMomentSendResult();
  }catch(e){
    /* §10.4 详情 E4 错误降级 */
    var msg = (e.status === 403) ? "无朋友圈查看权限，请联系管理员"
      : (e.status === 404) ? "朋友圈任务不存在"
      : (e.status === 502) ? "企微接口暂不可用" : "网络异常";
    $("moment-detail-body").innerHTML = '<div class="empty">详情加载失败：' + esc(msg) + "</div>";
  }
}

/* 送达明细分页（E5，§10.3.4：3 列，无 send_state） */
async function loadMomentSendResult(){
  var box = $("moment-sendresult-body");
  if(!box) return;
  try{
    var url = MOMENT_API + "/" + momentDetailId + "/send-result?page=" + momentDetailPage + "&page_size=10";
    if(momentDetailMemberFilter) url += "&member_userid=" + encodeURIComponent(momentDetailMemberFilter);
    var data = await api("GET", url);
    momentDetailTotalPages = Math.max(1, Math.ceil(data.total / 10));
    $("momentdetail-pageinfo").textContent = "送达明细共 " + data.total + " 条 · 第 " + momentDetailPage + " / " + momentDetailTotalPages + " 页";
    $("momentdetail-prev").disabled = momentDetailPage <= 1;
    $("momentdetail-next").disabled = momentDetailPage >= momentDetailTotalPages;
    var rows = (data.items || []).map(function(r){
      return "<tr>"
        + "<td>" + (r.member_name ? esc(r.member_name) + "（" : "")
        + "<span style='color:var(--text-3)'>" + esc(maskEuid(r.member_userid)) + "</span>"
        + (r.member_name ? "）" : "") + "</td>"
        + "<td>" + (r.customer_name ? esc(r.customer_name) + "（" : "")
        + "<span style='color:var(--text-3)'>" + esc(maskEuid(r.external_userid)) + "</span>"
        + (r.customer_name ? "）" : "") + "</td>"
        + "<td>" + fmtTime(r.sync_time) + "</td>"
        + "</tr>";
    }).join("") || '<tr><td colspan="3"><div class="empty">暂无送达明细（成员发表后回执拉取生成）</div></td></tr>';
    box.innerHTML = "<table class='minitbl'><thead><tr><th>送达成员</th><th>送达客户</th><th>同步时间</th></tr></thead>"
      + "<tbody>" + rows + "</tbody></table>";
  }catch(e){
    var msg = (e.status === 403) ? "无查看权限"
      : (e.status === 404) ? "朋友圈任务不存在"
      : (e.status === 502) ? "企微接口暂不可用" : "网络异常";
    box.innerHTML = '<div class="empty">送达明细加载失败：' + esc(msg) + "</div>";
  }
}

$("momentdetail-prev").onclick = function(){ if(momentDetailPage > 1){ momentDetailPage--; loadMomentSendResult(); } };
$("momentdetail-next").onclick = function(){ if(momentDetailPage < momentDetailTotalPages){ momentDetailPage++; loadMomentSendResult(); } };

/* 手动刷新（E6，§10.3.5：submitting→阶段 A，其余→阶段 B） */
$("btn-momentdetail-refresh").onclick = async function(){
  btnLoading(this, true, "刷新中…");
  try{
    var r = await api("POST", MOMENT_API + "/" + momentDetailId + "/refresh", {});
    showMsg(r.message || "回执已刷新");
    await renderMomentDetail();
  }catch(e){
    var msg = (e.status === 403) ? "无朋友圈查看权限"
      : (e.status === 404) ? "朋友圈任务不存在"
      : (e.status === 409) ? "请求过于频繁"
      : (e.status === 502) ? "企微接口暂不可用" : "网络异常";
    showMsg("刷新失败：" + msg, "error");
  }finally{
    btnLoading(this, false, "刷新回执");
  }
};

/* ================================================================
   组织架构（企微部门树 + 部门成员）
   ================================================================ */
var orgRoots = [];
var orgExpanded = {};
var orgSelected = null;
var orgMemberPage = 1, orgMemberTotalPages = 1;

function walkOrg(nodes, fn){
  (nodes || []).forEach(function(n){
    fn(n);
    if(n.children && n.children.length) walkOrg(n.children, fn);
  });
}

function findOrgNode(id, nodes){
  nodes = nodes || orgRoots;
  for(var i = 0; i < nodes.length; i++){
    if(nodes[i].id === id) return nodes[i];
    var hit = findOrgNode(id, nodes[i].children || []);
    if(hit) return hit;
  }
  return null;
}

async function loadOrgChart(){
  try{
    var data = await api("GET", SYNC_API + "/departments");
    orgRoots = data.items || [];
    var deptN = 0, storeN = 0, memberN = 0;
    walkOrg(orgRoots, function(n){
      deptN++;
      if(n.is_store) storeN++;
      memberN += (n.member_count || 0);
    });
    $("org-stat-dept").textContent = deptN;
    $("org-stat-store").textContent = storeN;
    $("org-stat-member").textContent = memberN;
    if(!orgSelected && orgRoots.length) orgSelected = orgRoots[0];
    renderOrgTree();
    if(orgSelected) loadOrgMembers(1);
  }catch(e){
    $("org-tree").innerHTML = '<div class="empty">加载失败：' + esc(e.message) + '</div>';
  }
}

function renderOrgTree(){
  var box = $("org-tree");
  if(!orgRoots.length){
    box.innerHTML = '<div class="empty">暂无组织数据——请先在「同步任务管理」触发通讯录同步</div>';
    return;
  }
  var kw = ($("org-kw").value || "").trim().toLowerCase();
  box.innerHTML = renderOrgNodes(orgRoots, 0, kw);
  Array.prototype.forEach.call(box.querySelectorAll("[data-org-toggle]"), function(el){
    el.onclick = function(e){
      e.stopPropagation();
      var wid = parseInt(el.getAttribute("data-org-toggle"), 10);
      orgExpanded[wid] = !(orgExpanded[wid] !== false);
      renderOrgTree();
    };
  });
  Array.prototype.forEach.call(box.querySelectorAll("[data-org-id]"), function(el){
    el.onclick = function(){
      var id = parseInt(el.getAttribute("data-org-id"), 10);
      orgSelected = findOrgNode(id);
      renderOrgTree();
      loadOrgMembers(1);
    };
  });
}

function renderOrgNodes(nodes, depth, kw){
  var html = "";
  (nodes || []).forEach(function(n){
    var name = n.name || "";
    var selfMatch = !kw || name.toLowerCase().indexOf(kw) >= 0 || String(n.wecom_dept_id).indexOf(kw) >= 0;
    var childHtml = renderOrgNodes(n.children || [], depth + 1, kw);
    if(kw && !selfMatch && !childHtml) return;
    var hasChildren = n.children && n.children.length > 0;
    var open = kw ? true : (orgExpanded[n.wecom_dept_id] !== false);
    var pad = 8 + depth * 16;
    var active = orgSelected && orgSelected.id === n.id ? " active" : "";
    html += '<div class="org-node' + active + '" data-org-id="' + n.id + '" style="padding-left:' + pad + 'px">'
      + '<span class="tree-toggle' + (hasChildren ? (open ? " open" : "") : " leaf") + '" data-org-toggle="' + n.wecom_dept_id + '">' + (hasChildren ? "▸" : "") + '</span>'
      + '<span class="nm">' + esc(name)
      + (n.is_store ? ' <span class="store-badge">门店</span>' : '')
      + (n.status !== 1 ? ' <span class="tag neutral">失效</span>' : '')
      + '</span>'
      + '<span class="cnt">' + (n.member_count || 0) + '</span>'
      + '</div>';
    if(hasChildren && open) html += childHtml;
  });
  return html;
}

async function loadOrgMembers(p){
  if(p !== undefined) orgMemberPage = p;
  if(!orgSelected){
    $("tb-org-member").innerHTML = '<tr><td colspan="7"><div class="empty">选择左侧部门查看成员</div></td></tr>';
    $("org-member-sub").textContent = "请选择左侧部门";
    return;
  }
  $("org-member-sub").textContent = orgSelected.name + " · 企微部门ID " + orgSelected.wecom_dept_id + " · 直属在职 " + (orgSelected.member_count || 0);
  var url = SYNC_API + "/members?page=" + orgMemberPage + "&page_size=20&department_id=" + orgSelected.id;
  var kw = $("org-member-kw").value.trim();
  if(kw) url += "&keyword=" + encodeURIComponent(kw);
  var st = $("org-member-status").value;
  if(st !== "") url += "&status=" + st;
  try{
    var data = await api("GET", url);
    orgMemberTotalPages = Math.max(1, Math.ceil((data.total || 0) / 20));
    $("org-member-total").textContent = "共 " + (data.total || 0) + " 条";
    $("org-member-cur").textContent = orgMemberPage + " / " + orgMemberTotalPages;
    $("org-member-prev").disabled = orgMemberPage <= 1;
    $("org-member-next").disabled = orgMemberPage >= orgMemberTotalPages;
    if(!data.items || !data.items.length){
      $("tb-org-member").innerHTML = '<tr><td colspan="7"><div class="empty">该部门暂无成员</div></td></tr>';
      return;
    }
    $("tb-org-member").innerHTML = data.items.map(function(m){
      return "<tr><td>" + esc(m.name) + "</td>"
        + "<td>" + esc(m.wecom_userid) + "</td>"
        + "<td>" + (m.position ? esc(m.position) : "—") + "</td>"
        + "<td>" + esc((m.department_names || []).join("、") || "—") + "</td>"
        + "<td>" + (m.is_leader ? "<span class='tag primary'>是</span>" : "—") + "</td>"
        + "<td>" + (m.mobile_masked ? esc(m.mobile_masked) : "—") + "</td>"
        + "<td>" + (m.status === 1 ? "<span class='tag success'>在职</span>" : "<span class='tag neutral'>离职</span>") + "</td></tr>";
    }).join("");
  }catch(e){
    $("tb-org-member").innerHTML = '<tr><td colspan="7"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

$("btn-org-refresh").onclick = function(){ loadOrgChart(); };
$("org-kw").oninput = function(){ renderOrgTree(); };
$("btn-org-member-search").onclick = function(){ loadOrgMembers(1); };
$("org-member-kw").onkeydown = function(e){ if(e.key === "Enter") loadOrgMembers(1); };
$("org-member-prev").onclick = function(){ if(orgMemberPage > 1) loadOrgMembers(orgMemberPage - 1); };
$("org-member-next").onclick = function(){ if(orgMemberPage < orgMemberTotalPages) loadOrgMembers(orgMemberPage + 1); };

/* ================================================================
   页面一：部门与门店
   ================================================================ */
var deptTree = [];         // 原始部门树（接口返回）
var deptFlat = [];          // 平铺部门（含层级深度）
var deptExpanded = {};      // 展开状态（wecom_dept_id -> bool，默认展开）
var selectedDeptId = null;  // 当前选中部门（成员列表联动）

function flattenTree(nodes, depth, parentHidden){
  var out = [];
  (nodes || []).forEach(function(n){
    // 收起只隐藏后代，节点自身必须始终可见（与组织架构页行为一致）
    var selfCollapsed = deptExpanded[n.wecom_dept_id] !== true;  // 默认收起
    out.push({ node: n, depth: depth, hidden: parentHidden });
    if(n.children && n.children.length){
      out = out.concat(flattenTree(n.children, depth + 1, parentHidden || selfCollapsed));
    }
  });
  return out;
}

async function loadDepartments(){
  try{
    var data = await api("GET", SYNC_API + "/departments");
    deptTree = data.items || [];
    deptFlat = flattenTree(deptTree, 0, false);
    renderDeptTable();
  }catch(e){
    $("tb-dept").innerHTML = '<tr><td colspan="8"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

function renderDeptTable(){
  var tb = $("tb-dept");
  if(!deptTree.length){
    tb.innerHTML = '<tr><td colspan="8"><div class="empty">暂无部门数据——请先在「同步任务管理」手动触发通讯录同步</div></td></tr>';
    return;
  }
  deptFlat = flattenTree(deptTree, 0, false);  // 按最新展开状态重算 hidden
  var html = "";
  deptFlat.forEach(function(it){
    if(it.hidden) return;  // 收起状态下的后代行不渲染
    var n = it.node;
    var hasChildren = n.children && n.children.length > 0;
    var expanded = deptExpanded[n.wecom_dept_id] === true;  // 默认收起
    var indent = "";
    for(var i = 0; i < it.depth; i++) indent += '<span class="tree-indent" style="width:18px"></span>';
    var toggleCls = "tree-toggle" + (hasChildren ? (expanded ? " open" : "") : " leaf");
    html += "<tr data-dept=\"" + n.id + "\">"
      + "<td>" +   "<span class=\"" + toggleCls + "\" data-wid=\"" + n.wecom_dept_id + "\">" + (hasChildren ? "▸" : "") + "</span>"
      +   indent
      +   "<span class=\"cell-main\">" + esc(n.name)
      +     (n.is_store ? " <span class=\"store-badge\"><svg class=\"ico\" style=\"width:13px;height:13px\"><use href=\"#i-store\"/></svg>门店</span>" : "")
      +   "</span></td>"
      + "<td>" + n.wecom_dept_id + "</td>"
      + "<td>" + (n.member_count || 0) + "</td>"
      + "<td><button type=\"button\" class=\"sw" + (n.is_store ? " on" : "") + "\" data-act=\"store-toggle\" data-id=\"" + n.id + "\" title=\"门店标记\"></button></td>"
      + "<td>" + (n.store_name ? esc(n.store_name) : "<span class=\"cell-sub\">—</span>") + "</td>"
      + "<td>" + (n.status === 1 ? "<span class=\"tag success\">有效</span>" : "<span class=\"tag neutral\">失效</span>") + "</td>"
      + "<td>" + fmtTime(n.sync_time) + "</td>"
      + "<td><button class=\"tbtn\" data-act=\"store-edit\" data-id=\"" + n.id + "\">编辑映射</button></td>"
      + "</tr>";
  });
  tb.innerHTML = html;

  Array.prototype.forEach.call(tb.querySelectorAll(".tree-toggle"), function(t){
    if(t.classList.contains("leaf")) return;
    t.onclick = function(e){
      e.stopPropagation();
      var wid = parseInt(t.dataset.wid, 10);
      deptExpanded[wid] = !(deptExpanded[wid] === true);  // 默认收起，点击切换
      renderDeptTable();
    };
  });
  Array.prototype.forEach.call(tb.querySelectorAll("[data-act=store-toggle]"), function(b){
    b.onclick = function(e){ e.stopPropagation(); quickToggleStore(parseInt(b.dataset.id, 10), b); };
  });
  Array.prototype.forEach.call(tb.querySelectorAll("[data-act=store-edit]"), function(b){
    b.onclick = function(e){ e.stopPropagation(); openStoreMapModal(parseInt(b.dataset.id, 10)); };
  });
  Array.prototype.forEach.call(tb.querySelectorAll("tr[data-dept]"), function(tr){
    tr.onclick = function(){
      var id = parseInt(tr.dataset.dept, 10);
      selectedDeptId = (selectedDeptId === id) ? null : id;
      var node = null;
      deptFlat.forEach(function(it){ if(it.node.id === id) node = it.node; });
      $("member-sub").textContent = selectedDeptId && node ? node.name : "全部部门";
      loadMembers(1);
    };
  });
}

/* 行内开关：直接切换 is_store */
async function quickToggleStore(deptId, btn){
  var node = null;
  deptFlat.forEach(function(it){ if(it.node.id === deptId) node = it.node; });
  if(!node) return;
  var target = !node.is_store;
  btn.disabled = true;
  try{
    var data = await api("PUT", SYNC_API + "/departments/store-mapping", {
      department_id: deptId, is_store: target, store_name: node.store_name
    });
    node.is_store = data.is_store;
    node.store_name = data.store_name;
    renderDeptTable();
    showMsg(target ? "已标记为门店（" + (data.store_name || "") + "）" : "已取消门店标记");
  }catch(e){
    showMsg("门店标记更新失败：" + e.message, "error");
  }finally{
    btn.disabled = false;
  }
}

/* 编辑映射弹窗 */
var mapEditDeptId = null;
function openStoreMapModal(deptId){
  var node = null;
  deptFlat.forEach(function(it){ if(it.node.id === deptId) node = it.node; });
  if(!node) return;
  mapEditDeptId = deptId;
  $("map-dept").value = node.name + "（企微ID " + node.wecom_dept_id + "）";
  $("map-store").value = node.store_name || "";
  setSwitch($("map-isstore"), !!node.is_store);
  openModal("m-storemap");
}

function setSwitch(el, on){
  el.classList.toggle("on", !!on);
  el.setAttribute("aria-checked", on ? "true" : "false");
}

$("map-isstore").onclick = function(){ setSwitch(this, !this.classList.contains("on")); };

$("btn-map-save").onclick = async function(){
  if(mapEditDeptId == null) return;
  var isStore = $("map-isstore").classList.contains("on");
  var storeName = $("map-store").value.trim();
  btnLoading(this, true, "保存中...");
  try{
    var data = await api("PUT", SYNC_API + "/departments/store-mapping", {
      department_id: mapEditDeptId, is_store: isStore, store_name: storeName || null
    });
    deptFlat.forEach(function(it){
      if(it.node.id === mapEditDeptId){ it.node.is_store = data.is_store; it.node.store_name = data.store_name; }
    });
    renderDeptTable();
    closeModal("m-storemap");
    showMsg("门店映射已更新，统计数据将在下次同步后按新映射聚合");
  }catch(e){
    showMsg("保存失败：" + e.message, "error");
  }finally{
    btnLoading(this, false, "保存映射");
  }
};

$("btn-dept-refresh").onclick = function(){ loadDepartments(); loadMembers(1); };

/* ---------- 成员列表 ---------- */
var memberPage = 1, memberTotalPages = 1;

async function loadMembers(p){
  if(p !== undefined) memberPage = p;
  var url = SYNC_API + "/members?page=" + memberPage + "&page_size=10";
  var kw = $("member-kw").value.trim();
  if(kw) url += "&keyword=" + encodeURIComponent(kw);
  var st = $("member-status").value;
  if(st !== "") url += "&status=" + st;
  if(selectedDeptId) url += "&department_id=" + selectedDeptId;
  try{
    var data = await api("GET", url);
    memberTotalPages = Math.max(1, Math.ceil(data.total / 10));
    if(memberPage > memberTotalPages) memberPage = memberTotalPages;
    $("member-total").textContent = "共 " + data.total + " 条";
    $("member-cur").textContent = memberPage + " / " + memberTotalPages;
    $("member-prev").disabled = memberPage <= 1;
    $("member-next").disabled = memberPage >= memberTotalPages;
    var tb = $("tb-member");
    if(!data.items.length){
      tb.innerHTML = '<tr><td colspan="8"><div class="empty">暂无成员数据</div></td></tr>';
      return;
    }
    tb.innerHTML = data.items.map(function(m){
      return "<tr>"
        + "<td>" + esc(m.name) + "</td>"
        + "<td>" + esc(m.wecom_userid) + "</td>"
        + "<td>" + (m.position ? esc(m.position) : "—") + "</td>"
        + "<td>" + (m.department_names.length ? esc(m.department_names.join("、")) : "—") + "</td>"
        + "<td>" + (m.is_leader ? '<span class="tag primary">负责人</span>' : "—") + "</td>"
        + "<td>" + (m.mobile_masked ? esc(m.mobile_masked) : "—") + "</td>"
        + "<td>" + (m.status === 1 ? '<span class="tag success">在职</span>' : '<span class="tag neutral">离职</span>') + "</td>"
        + "<td>" + fmtTime(m.sync_time) + "</td>"
        + "</tr>";
    }).join("");
  }catch(e){
    $("tb-member").innerHTML = '<tr><td colspan="8"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

$("btn-member-search").onclick = function(){ loadMembers(1); };
$("member-kw").addEventListener("keydown", function(e){ if(e.key === "Enter") loadMembers(1); });
$("member-prev").onclick = function(){ if(memberPage > 1) loadMembers(memberPage - 1); };
$("member-next").onclick = function(){ if(memberPage < memberTotalPages) loadMembers(memberPage + 1); };

/* ================================================================
   页面二：同步任务管理
   ================================================================ */
var syncPage = 1, syncTotalPages = 1;
var syncPollTimer = null;
/* P2 SSE 状态：_sseAbort 用于断开 fetch 流；_sseActive 表示 SSE 是否在工作中；
   _sseRetry 重连计数（最多 3 次后降级轮询）。 */
var _sseAbort = null;
var _sseActive = false;
var _sseRetry = 0;
var _SSE_MAX_RETRY = 3;

var TYPE_LABEL = { contact: "通讯录", customer: "客户", customer_init: "客户初始化", customer_delta: "客户增量", group: "客户群", groups: "客户群", tag: "标签", tags: "标签", stat: "统计", stats: "行为统计", group_stats: "客户群统计", oper_log: "成员操作日志", stats_backfill: "统计回填", event_consume: "事件消费" };
/* 执行日志「对象类型」中英映射（wecom_sync_log.object_type，见各 sync 模块 OBJECT_* 常量） */
var OBJECT_TYPE_LABEL = { department: "部门", member: "成员", customer: "客户", group: "客户群", corp_tag: "企业标签", stat_member: "成员行为统计", stat_group: "客户群统计", member_oper_log: "成员操作日志", init_member_skip: "初始化跳过成员" };
var TRIGGER_LABEL = { manual: "手动", cron: "定时", event: "回调" };
var STATUS_TAG = {
  running: '<span class="tag primary">执行中</span>',
  success: '<span class="tag success">成功</span>',
  partial: '<span class="tag warning">部分成功</span>',
  failed:  '<span class="tag danger">失败</span>'
};
var ACTION_LABEL = { insert: "新增", update: "更新", delete: "删除", skip: "跳过" };

/* 行级 diff 缓存：taskId -> 行签名（状态/进度/计数 拼接），签名一致跳过 DOM 重写。
   性能优化（P0）：原实现每次 2s 轮询都 innerHTML 全表重建，导致 DOM 大量销毁重建、
   事件监听器反复绑定。改为按行 id 复用，仅更新签名变化的行。 */
var _syncRowSigs = {};

function _syncRowSig(it){
  return [it.status, it.progress, it.success, it.fail, it.total, it.elapsed_seconds, it.end_time].join("|");
}

function _renderSyncRow(it){
  var progressCell;
  if(it.status === "running"){
    var pct = it.progress == null ? 0 : it.progress;
    progressCell = '<span class="progress' + (it.fail > 0 ? " warn" : "") + '"><span class="bar" style="width:' + pct + '%"></span></span> <span class="cell-sub">' + pct + "%</span>";
  }else{
    progressCell = "—";
  }
  return "<td>#" + it.id + "</td>"
    + "<td>" + (TYPE_LABEL[it.task_type] || esc(it.task_type)) + "</td>"
    + "<td>" + (TRIGGER_LABEL[it.trigger_type] || esc(it.trigger_type)) + "</td>"
    + "<td>" + (STATUS_TAG[it.status] || esc(it.status)) + "</td>"
    + "<td>" + progressCell + "</td>"
    + "<td><span style='color:var(--success)'>" + it.success + "</span> / <span style='color:" + (it.fail ? "var(--danger)" : "var(--text-3)") + "'>" + it.fail + "</span> / " + it.total + "</td>"
    + "<td>" + fmtTime(it.start_time) + "</td>"
    + "<td>" + (it.elapsed_seconds == null ? "—" : it.elapsed_seconds + "s") + "</td>"
    + "<td><button class='tbtn' data-log='" + it.id + "'>查看日志</button></td>";
}

/* P1 乐观 UI：触发同步后立即在表格顶部插一行 running 占位（不等下一次轮询），
   后续 loadSyncTasks 会用真实数据替换该行（行 diff 算法自动识别）。 */
function prependOptimisticRow(taskId, taskType){
  if(taskId == null) return;
  var tb = $("tb-synctask");
  if(!tb) return;
  // 已有同 id 行（例如重复触发）→ 不重复插
  if(tb.querySelector('tr[data-task-id="' + taskId + '"]')) return;
  // 空状态行 → 清掉
  var emptyRow = tb.querySelector("tr:not([data-task-id])");
  if(emptyRow) emptyRow.remove();
  var tr = document.createElement("tr");
  tr.dataset.taskId = String(taskId);
  tr.innerHTML = _renderSyncRow({
    id: taskId,
    task_type: taskType,
    trigger_type: "manual",
    status: "running",
    total: 0, success: 0, fail: 0,
    progress: 0,
    start_time: new Date().toISOString(),
    elapsed_seconds: 0,
  });
  var btn = tr.querySelector("[data-log]");
  if(btn) btn.onclick = function(){ openSyncLog(parseInt(btn.dataset.log, 10)); };
  tb.insertBefore(tr, tb.firstChild);
  // 标记签名（占位行的签名）—— 下一次 loadSyncTasks 拿到真实数据会触发重写
  _syncRowSigs[String(taskId)] = "optimistic";
  // 启动轮询（乐观行意味着有 running 任务）
  scheduleSyncPoll(true);
}

/* —— 定时任务区块（GET /sync/scheduled-jobs；手动执行复用既有触发接口，run_path 后端下发） —— */
var __schedJobs = [];
async function loadSchedJobs(){
  var tb = $("tb-schedjobs");
  try{
    var data = await api("GET", SYNC_API + "/scheduled-jobs");
    // 失败/部分成功任务置顶（其余保持清单原顺序，stable sort）
    __schedJobs = (data.items || []).slice().sort(function(a, b){
      var bad = function(x){ return x.last_status === "failed" || x.last_status === "partial"; };
      return (bad(a) ? 0 : 1) - (bad(b) ? 0 : 1);
    });
    var aliveTip = data.scheduler_alive ? "" : "<div class='alert warn' style='margin:8px 0'><svg class='ico'><use href='#i-warn'/></svg>调度器未挂载（服务启动窗口期），「下次运行」暂不可见；手动执行不受影响</div>";
    tb.innerHTML = __schedJobs.length ? __schedJobs.map(function(j, i){
      var lastCell = "—";
      if(j.last_status){
        lastCell = fmtTime(j.last_start_time)
          + (j.last_end_time ? "<span class='cell-sub'> ~ " + fmtTime(j.last_end_time) + "</span>" : "");
      }
      var cntCell = j.last_status
        ? (j.last_success + " / " + j.last_fail + " / " + j.last_total) : "—";
      var statusCell = j.running
        ? '<span class="tag primary">运行中</span>'
        : (STATUS_TAG[j.last_status] || '<span class="tag neutral">未运行</span>');
      var ops = canSyncTrigger()
        ? "<button class='tbtn' data-sjrun='" + i + "'>立即执行</button>" : "—";
      var rowCls = j.last_status === "failed" ? ' class="sched-row-failed"'
        : (j.last_status === "partial" ? ' class="sched-row-warn"' : "");
      return "<tr" + rowCls + ">"
        + "<td><div class='cell-main'>" + esc(j.name) + "</div></td>"
        + "<td>" + (j.trigger === "cron" ? "定时" : "间隔") + "</td>"
        + "<td><span class='cell-sub'>" + esc(j.schedule) + "</span></td>"
        + "<td>" + (j.next_run_time ? fmtTime(j.next_run_time) : (data.scheduler_alive ? "—" : "<span class='cell-sub'>调度器未挂载</span>")) + "</td>"
        + "<td>" + lastCell + "</td>"
        + "<td>" + statusCell + "</td>"
        + "<td>" + cntCell + "</td>"
        + "<td>" + ops + "</td></tr>";
    }).join("") : '<tr><td colspan="8"><div class="empty">无注册任务</div></td></tr>';
    Array.prototype.forEach.call(tb.querySelectorAll("[data-sjrun]"), function(b){
      b.onclick = function(){ runSchedJob(parseInt(b.dataset.sjrun, 10)); };
    });
    var tip = document.getElementById("schedjobs-alive-tip");
    if(tip){ tip.remove(); }
    if(aliveTip){
      var div = document.createElement("div");
      div.id = "schedjobs-alive-tip";
      div.innerHTML = aliveTip;
      tb.parentElement.parentElement.insertBefore(div, tb.parentElement);
    }
  }catch(e){
    tb.innerHTML = '<tr><td colspan="8"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}
async function runSchedJob(i){
  var j = __schedJobs[i];
  if(!j || !canSyncTrigger()) return;
  if(!window.confirm("立即执行「" + j.name + "」？\n后台执行，进度与结果见下方「同步任务管理」列表；重复执行前请确认无运行中任务。")) return;
  var base = j.run_path.indexOf("moment:") === 0 ? MOMENT_API : SYNC_API;
  var path = j.run_path.replace(/^moment:/, "");
  try{
    var r = await api("POST", base + path, {});
    showMsg(r.message || ("「" + j.name + "」已触发" + (r.task_id ? "（任务 #" + r.task_id + "）" : "") + "，进度见下方任务列表"));
    loadSyncTasks();
    loadSchedJobs();
  }catch(e){
    if(e.status === 409){
      showMsg("触发被拒：存在运行中的同类/互斥任务（409），稍后再试或先查看任务列表", "error");
    }else{
      showMsg("触发失败：" + (e.message || "未知错误"), "error");
    }
  }
}

async function loadSyncTasks(){
  var url = SYNC_API + "/tasks?page=" + syncPage + "&page_size=10";
  var t = $("flt-type").value; if(t) url += "&task_type=" + t;
  var s = $("flt-status").value; if(s) url += "&status=" + s;
  try{
    var data = await api("GET", url);
    syncTotalPages = Math.max(1, Math.ceil(data.total / 10));
    if(syncPage > syncTotalPages){ syncPage = syncTotalPages; return loadSyncTasks(); }
    $("sync-total").textContent = "共 " + data.total + " 条";
    $("sync-cur").textContent = syncPage + " / " + syncTotalPages;
    $("sync-prev").disabled = syncPage <= 1;
    $("sync-next").disabled = syncPage >= syncTotalPages;
    var tb = $("tb-synctask");
    if(!data.items.length){
      tb.innerHTML = '<tr><td colspan="9"><div class="empty">暂无同步任务——点击右上角「手动同步通讯录」开始</div></td></tr>';
      _syncRowSigs = {};
    }else{
      // 行 diff：建立现有行 id->tr 索引，按数据顺序复用/新建/更新
      var existingRows = {};
      Array.prototype.forEach.call(tb.querySelectorAll("tr[data-task-id]"), function(tr){
        existingRows[tr.dataset.taskId] = tr;
      });
      var newSigs = {};
      var fragment = document.createDocumentFragment();
      data.items.forEach(function(it){
        var id = String(it.id);
        var sig = _syncRowSig(it);
        newSigs[id] = sig;
        var tr = existingRows[id];
        if(tr && _syncRowSigs[id] === sig){
          // 签名一致 → 复用 DOM（只移动位置，不重写）
          fragment.appendChild(tr);
          return;
        }
        if(!tr){
          tr = document.createElement("tr");
          tr.dataset.taskId = id;
        }
        tr.innerHTML = _renderSyncRow(it);
        var btn = tr.querySelector("[data-log]");
        if(btn) btn.onclick = function(){ openSyncLog(parseInt(btn.dataset.log, 10)); };
        fragment.appendChild(tr);
      });
      // 整体替换（保留复用的 tr，只重写变化的）
      tb.innerHTML = "";
      tb.appendChild(fragment);
      _syncRowSigs = newSigs;
    }
    _adjustSyncPollBackoff(data.items);  // P1 退避决策
    scheduleSyncPoll(data.items.some(function(it){ return it.status === "running"; }));
  }catch(e){
    $("tb-synctask").innerHTML = '<tr><td colspan="9"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
    _syncRowSigs = {};
  }
}

/* P1 指数退避：进度有变化保持 2s，无变化按 2→4→8→10s 封顶退避。
   长时间运行但进度停滞的任务（例如网络慢、单片耗时长）不再每 2s 空轮。 */
var _syncPollInterval = 2000;
var _syncLastSig = "";
var _SYNC_POLL_MIN = 2000, _SYNC_POLL_MAX = 10000;

function _computeSyncSig(items){
  // 用所有 running 任务的 id+progress+success+fail 作为"是否有变化"签名
  return items.filter(function(it){ return it.status === "running"; })
    .map(function(it){ return it.id + ":" + (it.progress || 0) + ":" + it.success + ":" + it.fail; })
    .join("|");
}

function scheduleSyncPoll(hasRunning){
  if(syncPollTimer){ clearTimeout(syncPollTimer); syncPollTimer = null; }
  if(!hasRunning){
    $("sync-refresh-hint").textContent = "";
    _syncPollInterval = _SYNC_POLL_MIN;
    _syncLastSig = "";
    return;
  }
  _scheduleNextSyncPoll();
}

function _scheduleNextSyncPoll(){
  var hint = "存在执行中任务，每 " + (_syncPollInterval / 1000) + " 秒自动刷新…";
  $("sync-refresh-hint").textContent = hint;
  syncPollTimer = setTimeout(async function(){
    syncPollTimer = null;
    if(document.visibilityState !== "visible"){
      // Tab 后台：不轮询，但保留调度（visibilitychange 会立即触发 loadSyncTasks）
      _scheduleNextSyncPoll();
      return;
    }
    if(!document.querySelector("#page-sync.active")){
      _scheduleNextSyncPoll();
      return;
    }
    await loadSyncTasks();  // loadSyncTasks 内会调 scheduleSyncPoll，形成自递归
  }, _syncPollInterval);
}

/* 供 loadSyncTasks 在完成渲染后调用：比较签名决定下次间隔 */
function _adjustSyncPollBackoff(items){
  var sig = _computeSyncSig(items);
  if(sig !== _syncLastSig){
    _syncPollInterval = _SYNC_POLL_MIN;  // 有变化 → 重置
    _syncLastSig = sig;
  }else{
    _syncPollInterval = Math.min(_SYNC_POLL_MAX, _syncPollInterval * 2);  // 无变化 → 退避
  }
}

/* ============================================================
   P2 SSE：fetch + ReadableStream 替代轮询
   - 用 fetch 而非 EventSource，因为 EventSource 不能带 Authorization header
   - 收到 progress 事件 → 用内联的 running items 更新 sync-task 表对应行
   - 连接失败/断开自动重连（最多 3 次），超过降级到现有轮询
   ============================================================ */
function stopSyncStream(){
  if(_sseAbort){ _sseAbort.abort(); _sseAbort = null; }
  _sseActive = false;
}

async function startSyncStream(){
  if(_sseActive) return;             // 已在工作
  if(typeof TOKEN === "undefined" || !TOKEN) return;
  _sseActive = true;
  _sseAbort = new AbortController();
  try{
    var resp = await fetch(SYNC_API + "/stream", {
      method: "GET",
      headers: { "Authorization": "Bearer " + TOKEN, "Accept": "text/event-stream" },
      signal: _sseAbort.signal,
    });
    if(!resp.ok || !resp.body){
      throw new Error("SSE HTTP " + resp.status);
    }
    _sseRetry = 0;  // 连接成功 → 重置重试计数
    // 连接成功：停掉轮询（SSE 接管）
    if(syncPollTimer){ clearTimeout(syncPollTimer); syncPollTimer = null; }
    $("sync-refresh-hint").textContent = "实时推送中…";

    var reader = resp.body.getReader();
    var decoder = new TextDecoder();
    var buf = "";
    while(true){
      var chunk = await reader.read();
      if(chunk.done) break;
      buf += decoder.decode(chunk.value, { stream: true });
      // SSE 事件以 \n\n 分隔
      var parts = buf.split("\n\n");
      buf = parts.pop();  // 最后一段可能不完整，留下次
      for(var i = 0; i < parts.length; i++){
        var p = parts[i];
        if(!p.trim() || p.charAt(0) === ":") continue;  // 心跳/注释
        var mEvent = p.match(/^event:\s*(\w+)/m);
        var mData = p.match(/^data:\s*([\s\S]+)$/m);
        if(mEvent && mEvent[1] === "progress" && mData){
          try{
            var payload = JSON.parse(mData[1]);
            _applySyncStreamItems(payload.items || []);
          }catch(parseErr){
            console.warn("SSE 数据解析失败", parseErr);
          }
        }
      }
    }
    // 流结束（服务端关闭）→ 重连
    throw new Error("SSE stream ended");
  }catch(err){
    _sseActive = false;
    if(err && err.name === "AbortError") return;  // 主动停止
    console.warn("SSE 断开", err && err.message);
    _sseRetry += 1;
    if(_sseRetry > _SSE_MAX_RETRY){
      // 超过重试上限 → 降级轮询
      $("sync-refresh-hint").textContent = "实时推送不可用，已切换轮询模式";
      _sseRetry = 0;
      // 重新走轮询（如果有 running 任务的话）
      loadSyncTasks();
      return;
    }
    // 指数退避重连：2s / 4s / 8s
    var delay = Math.min(8000, 1000 * Math.pow(2, _sseRetry));
    setTimeout(function(){
      if(document.visibilityState === "visible" && document.querySelector("#page-sync.active")){
        startSyncStream();
      }
    }, delay);
  }
}

/* 接收 SSE 推送的 running 任务列表，按 id 合并到 sync-task 表 */
function _applySyncStreamItems(runningItems){
  // 没在 sync 页 → 不渲染（但保留 SSE 连接）
  if(!document.querySelector("#page-sync.active")) return;
  var tb = $("tb-synctask");
  if(!tb) return;
  // 把每个 running 项更新到对应行；行不在当前页则跳过（保持简单）
  runningItems.forEach(function(it){
    var tr = tb.querySelector('tr[data-task-id="' + it.id + '"]');
    if(!tr) return;  // 当前页没有该行（例如分页外的）→ 跳过
    var sig = _syncRowSig(it);
    if(_syncRowSigs[String(it.id)] === sig) return;  // 签名一致 → 不重写
    tr.innerHTML = _renderSyncRow(it);
    var btn = tr.querySelector("[data-log]");
    if(btn) btn.onclick = function(){ openSyncLog(parseInt(btn.dataset.log, 10)); };
    _syncRowSigs[String(it.id)] = sig;
  });
  // 把已结束任务（之前是 running，现在不在 runningItems 里）标记为待刷新
  // 简单处理：触发一次完整刷新拉终态
  var currentRunningIds = {};
  runningItems.forEach(function(it){ currentRunningIds[String(it.id)] = true; });
  var needsRefresh = false;
  Object.keys(_syncRowSigs).forEach(function(id){
    var sig = _syncRowSigs[id];
    // 如果上一帧该行的签名包含 "running" 状态且现在不在 running 列表里 → 需要刷新拉终态
    if(sig.indexOf("running") === 0 && !currentRunningIds[id]){
      needsRefresh = true;
    }
  });
  if(needsRefresh) loadSyncTasks();
}

/* Tab 切回可见时立即刷新同步页面（运行中任务进度立即可见，不等下个轮询周期）；
   Tab 后台关闭 SSE 推送（省连接/省服务端资源），切回时重启。 */
document.addEventListener("visibilitychange", function(){
  var onSyncPage = !!document.querySelector("#page-sync.active");
  if(document.visibilityState !== "visible"){
    stopSyncStream();  // 后台关闭 SSE
    return;
  }
  if(!onSyncPage) return;
  loadSyncTasks();
  if(currentInitTaskId != null) loadInitProgress();
  startSyncStream();  // P2：切回可见时重启 SSE（如果已经在工作则 no-op）
});

$("btn-sync-search").onclick = function(){ syncPage = 1; loadSyncTasks(); };
$("btn-schedjobs-refresh").onclick = function(){ loadSchedJobs(); };
$("btn-sync-reset").onclick = function(){
  $("flt-type").value = ""; $("flt-status").value = "";
  syncPage = 1; loadSyncTasks(); showMsg("筛选条件已重置");
};
$("sync-prev").onclick = function(){ if(syncPage > 1){ syncPage--; loadSyncTasks(); } };
$("sync-next").onclick = function(){ if(syncPage < syncTotalPages){ syncPage++; loadSyncTasks(); } };

/* 手动触发通讯录同步 */
$("btn-sync-contact").onclick = async function(){
  btnLoading(this, true, "触发中...");
  try{
    var data = await api("POST", SYNC_API + "/contacts", {});
    showMsg(data.message || ("同步任务 #" + data.task_id + " 已开始后台执行"));
    syncPage = 1;
    prependOptimisticRow(data.task_id, "contact");  // P1 乐观 UI
    loadSyncTasks();
  }catch(e){
    showMsg("触发失败：" + e.message, "error");
  }finally{
    btnLoading(this, false, "手动同步通讯录");
  }
};

/* ---------- 同步日志弹窗 ---------- */
var logTaskId = null, logPage = 1, logTotalPages = 1;

function openSyncLog(taskId){
  logTaskId = taskId; logPage = 1;
  $("synclog-title").textContent = "任务 #" + taskId + " 执行日志";
  loadSyncLogs();
  openModal("m-synclog");
}

async function loadSyncLogs(){
  var url = SYNC_API + "/logs?task_id=" + logTaskId + "&page=" + logPage + "&page_size=20";
  try{
    var data = await api("GET", url);
    logTotalPages = Math.max(1, Math.ceil(data.total / 20));
    $("synclog-total").textContent = "共 " + data.total + " 条";
    $("log-cur").textContent = logPage + " / " + logTotalPages;
    $("log-prev").disabled = logPage <= 1;
    $("log-next").disabled = logPage >= logTotalPages;
    var tb = $("synclog-body");
    if(!data.items.length){
      tb.innerHTML = '<tr><td colspan="7"><div class="empty">暂无日志</div></td></tr>';
      return;
    }
    tb.innerHTML = data.items.map(function(l){
      return "<tr>"
        + "<td>" + fmtTime(l.sync_time) + "</td>"
        + "<td>" + esc(OBJECT_TYPE_LABEL[l.object_type] || l.object_type) + "</td>"
        + "<td>" + esc(l.object_key) + "</td>"
        + "<td>" + ((l.action === "skip" && l.status === 1) ? "已核对" : (ACTION_LABEL[l.action] || esc(l.action))) + "</td>"
        + "<td>" + (l.status === 1 ? '<span style="color:var(--success)">成功</span>' : '<span style="color:var(--danger)">失败</span>') + "</td>"
        + "<td>" + (l.error_code ? esc(l.error_code) : "—") + "</td>"
        + "<td style='max-width:260px;overflow:hidden;text-overflow:ellipsis' title=\"" + esc(l.error_msg || "") + "\">" + (l.error_msg ? esc(l.error_msg) : "—") + "</td>"
        + "</tr>";
    }).join("");
  }catch(e){
    $("synclog-body").innerHTML = '<tr><td colspan="7"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

$("log-prev").onclick = function(){ if(logPage > 1){ logPage--; loadSyncLogs(); } };
$("log-next").onclick = function(){ if(logPage < logTotalPages){ logPage++; loadSyncLogs(); } };

/* ================================================================
   页面四：用户管理（W3，仅 system:user:read 可见，写需 system:user:write）
   ================================================================ */
var userPage = 1, userTotalPages = 1;
var userEditId = null;      // null=新增模式
var userPwdId = null;
var SCOPE_LABEL = { ALL: "全部", SUB: "部门及下属", DEPT: "本部门", SELF: "本人", NONE: "无数据" };
var roleOptions = [];   // 角色选项：GET /users/role-options → [{code, name, data_scope}]（仅启用中的角色）

/* 角色选项：填充列表筛选与弹窗下拉（文案「名称（档位）」） */
async function loadRoleOptions(){
  try{
    var data = await api("GET", USERS_API + "/role-options");
    roleOptions = data.items || [];
  }catch(e){
    showMsg("角色选项加载失败：" + e.message, "error");
    return;
  }
  var filter = $("user-role-filter");
  var curFilter = filter.value;
  filter.innerHTML = '<option value="">全部角色</option>' + roleOptions.map(function(o){
    return '<option value="' + esc(o.code) + '">' + esc(o.name) + "（" + esc(o.data_scope) + "）</option>";
  }).join("");
  filter.value = curFilter;
}

/* 数据范围单元格：继承态「继承角色·<档位>」；覆盖态「<档位> · 覆盖」；兜底时追加一行说明 */
function userScopeCell(u){
  var isOverride = u.data_scope_override && u.data_scope_override !== "ROLE";
  var label = isOverride
    ? '<span class="tag primary">' + esc(u.data_scope) + " · 覆盖</span>"
    : '<span class="tag neutral mini">继承角色·' + esc(u.data_scope) + "</span>";
  var sub = "";
  if(u.data_scope_effective && u.data_scope_effective !== u.data_scope){
    sub = '<div class="cell-sub">未绑定部门，按本人生效</div>';
  }
  return label + sub;
}

/* 数据范围联动提示（PRD §3.9 U-05） */
function scopeHint(){
  var r = roleOptions.filter(function(x){ return x.code === $("u-role").value; })[0];
  var def = r ? r.data_scope : "—";
  var v = $("u-scope").value;
  var hint = (v === "ROLE" ? "角色默认：" + def : "覆盖角色默认 " + def);
  if(v === "DEPT" || v === "SUB"){ hint += "（需绑定企微账号或部门根，否则按本人生效）"; }
  $("u-scope-hint").textContent = hint;
}

/* 保存用户后：兜底提示（data_scope_effective !== data_scope，DEPT/SUB 无部门归属按本人生效） */
function scopeFallbackMsg(item){
  if(!item || item.data_scope_effective === item.data_scope) return "";
  return "；未绑定企微账号或部门根，" + item.data_scope + " 将按本人生效";
}

async function loadUsers(){
  var url = USERS_API + "?page=" + userPage + "&page_size=10";
  var role = $("user-role-filter").value;
  if(role) url += "&role=" + encodeURIComponent(role);
  var kw = $("user-kw").value.trim();
  if(kw) url += "&keyword=" + encodeURIComponent(kw);
  try{
    var data = await api("GET", url);
    window.__userRows = data.items;  // 编辑弹窗回填缓存
    userTotalPages = Math.max(1, Math.ceil(data.total / 10));
    if(userPage > userTotalPages){ userPage = userTotalPages; return loadUsers(); }
    $("user-total").textContent = "共 " + data.total + " 条";
    $("user-cur").textContent = userPage + " / " + userTotalPages;
    $("user-prev").disabled = userPage <= 1;
    $("user-next").disabled = userPage >= userTotalPages;
    var tb = $("tb-user");
    var canWrite = ME && ME.perms && ME.perms.indexOf("system:user:write") >= 0;
    if(!data.items.length){
      tb.innerHTML = '<tr><td colspan="10"><div class="empty">暂无用户</div></td></tr>';
      return;
    }
    tb.innerHTML = data.items.map(function(u){
      return "<tr>"
        + "<td>#" + u.id + "</td>"
        + "<td>" + esc(u.username) + "</td>"
        + "<td><span class='tag " + (u.role === "admin" ? "primary" : "neutral") + "'>" + esc(u.role_name) + "</span></td>"
        + "<td>" + userScopeCell(u) + "</td>"
        + "<td>" + (u.wecom_userid ? esc(u.wecom_userid) : "<span class='cell-sub'>—</span>") + "</td>"
        + "<td>" + (u.dept_scope != null ? u.dept_scope : "<span class='cell-sub'>—</span>") + "</td>"
        + "<td>" + (u.status === 1 ? '<span class="tag success">启用</span>' : '<span class="tag danger">停用</span>') + "</td>"
        + "<td style='max-width:140px;overflow:hidden;text-overflow:ellipsis' title=\"" + esc(u.remark || "") + "\">" + (u.remark ? esc(u.remark) : "<span class='cell-sub'>—</span>") + "</td>"
        + "<td>" + fmtTime(u.create_time) + "</td>"
        + "<td>" + (canWrite
            ? "<button class='tbtn' data-uedit='" + u.id + "'>编辑</button> <button class='tbtn' data-upwd='" + u.id + "'>重置密码</button>"
            : "<span class='cell-sub'>只读</span>") + "</td>"
        + "</tr>";
    }).join("");
    Array.prototype.forEach.call(tb.querySelectorAll("[data-uedit]"), function(b){
      b.onclick = function(){ openUserModal(parseInt(b.dataset.uedit, 10)); };
    });
    Array.prototype.forEach.call(tb.querySelectorAll("[data-upwd]"), function(b){
      b.onclick = function(){ openUserPwdModal(parseInt(b.dataset.upwd, 10)); };
    });
  }catch(e){
    $("tb-user").innerHTML = '<tr><td colspan="10"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

$("btn-user-search").onclick = function(){ userPage = 1; loadUsers(); };
$("user-kw").addEventListener("keydown", function(e){ if(e.key === "Enter"){ userPage = 1; loadUsers(); } });
$("btn-user-reset").onclick = function(){
  $("user-role-filter").value = ""; $("user-kw").value = "";
  userPage = 1; loadUsers(); showMsg("筛选条件已重置");
};
$("user-prev").onclick = function(){ if(userPage > 1){ userPage--; loadUsers(); } };
$("user-next").onclick = function(){ if(userPage < userTotalPages){ userPage++; loadUsers(); } };
$("btn-user-create").onclick = function(){ openUserModal(null); };

/* ---------- 操作审计（V1.0 M3：后台账号数据访问台账，system:audit:read） ---------- */
var auditPage = 1, auditTotalPages = 1;
function auditActionTag(a){
  if(a === "view") return '<span class="tag primary">查看敏感页</span>';
  if(a === "export") return '<span class="tag warning">导出数据</span>';
  if(a === "deny") return '<span class="tag danger">越权被拒</span>';
  return '<span class="tag neutral">' + esc(a) + '</span>';
}
function auditQuery(){
  var q = [];
  var act = $("audit-action").value;
  if(act) q.push("action=" + encodeURIComponent(act));
  var un = $("audit-username").value.trim();
  if(un) q.push("username=" + encodeURIComponent(un));
  var st = $("audit-start").value;
  if(st) q.push("start=" + encodeURIComponent(st + "T00:00:00"));
  var ed = $("audit-end").value;
  if(ed) q.push("end=" + encodeURIComponent(ed + "T23:59:59"));
  return q.join("&");
}
async function loadAudit(){
  var url = AUDIT_API + "/logs?page=" + auditPage + "&page_size=20";
  var q = auditQuery();
  if(q) url += "&" + q;
  try{
    var data = await api("GET", url);
    auditTotalPages = Math.max(1, Math.ceil(data.total / 20));
    if(auditPage > auditTotalPages){ auditPage = auditTotalPages; return loadAudit(); }
    $("audit-total").textContent = "共 " + data.total + " 条";
    $("audit-cur").textContent = auditPage + " / " + auditTotalPages;
    $("audit-prev").disabled = auditPage <= 1;
    $("audit-next").disabled = auditPage >= auditTotalPages;
    var tb = $("tb-audit");
    if(!data.items.length){
      tb.innerHTML = '<tr><td colspan="8"><div class="empty">暂无审计记录</div></td></tr>';
      return;
    }
    tb.innerHTML = data.items.map(function(r){
      /* deny（越权被拒）整行淡红警示：audit-deny class 走 #page-audit 专属样式 */
      var rowCls = r.action === "deny" ? "audit-row audit-deny" : "audit-row";
      return "<tr data-aid='" + r.id + "' class='" + rowCls + "' title='点击展开 User-Agent 详情'>"
        + "<td>#" + r.id + "</td>"
        + "<td>" + fmtTime(r.create_time) + "</td>"
        + "<td>" + esc(r.username) + "</td>"
        + "<td>" + auditActionTag(r.action) + "</td>"
        + "<td>" + (r.target ? esc(r.target) : "<span class='cell-sub'>—</span>") + "</td>"
        + "<td style='max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap' title=\"" + esc(r.scope || "") + "\">"
          + (r.scope ? esc(r.scope) : "<span class='cell-sub'>—</span>") + "</td>"
        + "<td>" + (r.client_ip ? esc(r.client_ip) : "<span class='cell-sub'>—</span>") + "</td>"
        + "<td style='max-width:160px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap' title=\"" + esc(r.remark || "") + "\">"
          + (r.remark ? esc(r.remark) : "<span class='cell-sub'>—</span>") + "</td>"
        + "</tr>"
        + "<tr class='audit-detail' data-for='" + r.id + "' style='display:none'>"
        + "<td></td><td colspan='7' class='cell-sub'>User-Agent：" + esc(r.user_agent || "—") + "</td></tr>";
    }).join("");
    Array.prototype.forEach.call(tb.querySelectorAll("tr.audit-row"), function(tr){
      tr.onclick = function(){
        var dt = tb.querySelector("tr.audit-detail[data-for='" + tr.dataset.aid + "']");
        if(dt) dt.style.display = (dt.style.display === "none") ? "" : "none";
      };
    });
  }catch(e){
    $("tb-audit").innerHTML = '<tr><td colspan="8"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}
$("btn-audit-search").onclick = function(){ auditPage = 1; loadAudit(); };
$("audit-username").addEventListener("keydown", function(e){ if(e.key === "Enter"){ auditPage = 1; loadAudit(); } });
$("btn-audit-reset").onclick = function(){
  $("audit-action").value = ""; $("audit-username").value = "";
  $("audit-start").value = ""; $("audit-end").value = "";
  auditPage = 1; loadAudit(); showMsg("筛选条件已重置");
};
$("audit-prev").onclick = function(){ if(auditPage > 1){ auditPage--; loadAudit(); } };
$("audit-next").onclick = function(){ if(auditPage < auditTotalPages){ auditPage++; loadAudit(); } };
$("btn-audit-refresh").onclick = function(){ loadAudit(); };
$("btn-audit-export").onclick = async function(){
  var btn = this;
  if(btn.classList.contains("loading")) return;
  btnLoading(btn, true);
  try{
    var url = AUDIT_API + "/export";
    var q = auditQuery();
    if(q) url += "?" + q;
    var r = await fetch(url, { headers: TOKEN ? { "Authorization": "Bearer " + TOKEN } : {} });
    if(r.status === 401){ gotoLogin(); return; }
    if(!r.ok){
      var msg = "HTTP " + r.status;
      try{ var err = await r.json(); if(typeof err.detail === "string") msg = err.detail; }catch(e2){}
      throw new Error(msg);
    }
    var blob = await r.blob();
    var a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "操作审计_" + new Date().toISOString().slice(0, 19).replace(/[T:]/g, "") + ".csv";
    document.body.appendChild(a); a.click(); a.remove();
    showMsg("已导出审计台账 CSV");
  }catch(e){
    showMsg("导出失败：" + e.message, "error");
  }finally{
    btnLoading(btn, false);
  }
};

function fillUserRoleSelect(selected){
  var sel = $("u-role");
  sel.innerHTML = roleOptions.map(function(o){
    return '<option value="' + esc(o.code) + '">' + esc(o.name) + "（" + esc(o.data_scope) + "）</option>";
  }).join("");
  if(selected && !roleOptions.some(function(o){ return o.code === selected; })){
    // 账号现持角色已停用（正常路径不可达）：补一项占位，避免下拉值丢失
    sel.insertAdjacentHTML("beforeend", '<option value="' + esc(selected) + '">' + esc(selected) + "（已停用）</option>");
  }
  sel.value = selected || (roleOptions.length ? "ops_manager" : "");
  if(!sel.value && sel.options.length){ sel.selectedIndex = 0; }
}

function openUserModal(userId){
  userEditId = userId;
  var isEdit = userId != null;
  $("user-modal-title").textContent = isEdit ? "编辑用户" : "新增用户";
  $("row-u-password").style.display = isEdit ? "none" : "";
  $("row-u-status").style.display = isEdit ? "" : "none";
  $("u-username").disabled = isEdit;
  $("u-username").value = ""; $("u-password").value = "";
  $("u-wecom").value = ""; $("u-dept").value = ""; $("u-remark").value = "";
  $("u-status").value = "1";
  $("u-scope").value = "ROLE";
  fillUserRoleSelect(isEdit ? null : "ops_manager");
  if(isEdit){
    // 用当前列表数据回填（列表未含时回退为空，保存时按字段级提交）
    var found = null;
    // 直接从最近一次数据取：缓存到 window.__userRows
    (window.__userRows || []).forEach(function(u){ if(u.id === userId) found = u; });
    if(found){
      $("u-username").value = found.username || "";
      fillUserRoleSelect(found.role || "ops_manager");
      $("u-scope").value = found.data_scope_override || "ROLE";
      $("u-wecom").value = found.wecom_userid || "";
      $("u-dept").value = found.dept_scope != null ? found.dept_scope : "";
      $("u-status").value = String(found.status);
      $("u-remark").value = found.remark || "";
    }
  }
  scopeHint();
  openModal("m-user");
}
$("u-role").onchange = scopeHint;
$("u-scope").onchange = scopeHint;

$("btn-user-save").onclick = async function(){
  if(userEditId == null){
    // ---- 新增 ----
    var username = $("u-username").value.trim();
    var password = $("u-password").value;
    if(!username){ showMsg("请填写用户名", "error"); return; }
    if(password.length < 8){ showMsg("初始密码至少 8 位", "error"); return; }
    if(!$("u-role").value){ showMsg("请选择角色", "error"); return; }
    btnLoading(this, true, "创建中...");
    try{
      var created = await api("POST", USERS_API, {
        username: username, password: password, role: $("u-role").value,
        data_scope_override: $("u-scope").value,
        wecom_userid: $("u-wecom").value.trim() || null,
        dept_scope: $("u-dept").value.trim() === "" ? null : parseInt($("u-dept").value, 10),
        remark: $("u-remark").value.trim() || null
      });
      closeModal("m-user");
      userPage = 1;
      loadUsers();
      showMsg("用户已创建（" + username + "）" + scopeFallbackMsg(created));
    }catch(e){
      showMsg("创建失败：" + e.message, "error");
    }finally{
      btnLoading(this, false, "保存用户");
    }
  }else{
    // ---- 编辑：字段级提交（未填写的可空字段显式传 null = 清空） ----
    if(!$("u-role").value){ showMsg("请选择角色", "error"); return; }
    var body = { role: $("u-role").value, status: parseInt($("u-status").value, 10),
                 data_scope_override: $("u-scope").value };
    var wecom = $("u-wecom").value.trim();
    var dept = $("u-dept").value.trim();
    body.wecom_userid = wecom === "" ? null : wecom;
    body.dept_scope = dept === "" ? null : parseInt(dept, 10);
    body.remark = $("u-remark").value.trim() || null;
    btnLoading(this, true, "保存中...");
    try{
      var updated = await api("PUT", USERS_API + "/" + userEditId, body);
      closeModal("m-user");
      loadUsers();
      showMsg("用户已更新" + scopeFallbackMsg(updated));
      // 编辑的是本人账号：权限/菜单以下一次 /me 为准，刷新页面使菜单显隐立即对齐
      if(ME && ME.user && ME.user.id === userEditId){ setTimeout(function(){ location.reload(); }, 900); }
    }catch(e){
      showMsg("保存失败：" + e.message, "error");
    }finally{
      btnLoading(this, false, "保存用户");
    }
  }
};

function openUserPwdModal(userId){
  userPwdId = userId;
  $("np-password").value = "";
  openModal("m-userpwd");
}

$("btn-userpwd-save").onclick = async function(){
  var pwd = $("np-password").value;
  if(pwd.length < 8){ showMsg("新密码至少 8 位", "error"); return; }
  btnLoading(this, true, "重置中...");
  try{
    var data = await api("POST", USERS_API + "/" + userPwdId + "/reset-password", { new_password: pwd });
    closeModal("m-userpwd");
    showMsg(data.message || "密码已重置，该用户全部会话已吊销");
  }catch(e){
    showMsg("重置失败：" + e.message, "error");
  }finally{
    btnLoading(this, false, "确认重置");
  }
};

/* ================================================================
   页面四b：角色权限配置（PRD §3.10，system:role:read 可见，写需 system:role:write）
   - 左侧角色列表（内置在前）+ 右侧分组权限点矩阵（目录来自 GET /roles/perms，单一事实来源）
   - 「保存权限」同时提交 perms 与 data_scope；保存本人角色后刷新页面使菜单显隐对齐
   ================================================================ */
var curRoleCode = "admin";   // 当前选中的角色编码
var roleRows = [];           // GET /roles 列表
var curRoleDetail = null;    // GET /roles/{code} 详情（含 perms）
var permCatalog = null;      // GET /roles/perms 权限点目录
var roleDetailSeq = 0;       // 详情请求序号（防快速切换角色时旧响应覆盖新选中）
var ADMIN_LOCK_PERM_LIST = ["system:user:read", "system:user:write", "system:role:read", "system:role:write"];

function canRoleWrite(){
  return !!(ME && ME.perms && ME.perms.indexOf("system:role:write") >= 0);
}

async function loadRoleCatalog(){
  if(permCatalog) return permCatalog;
  try{
    permCatalog = await api("GET", ROLES_API + "/perms");
  }catch(e){
    permCatalog = { total: 0, groups: [] };
    showMsg("权限点目录加载失败：" + e.message, "error");
  }
  return permCatalog;
}

async function loadRoles(){
  // 写操作按钮仅对持有 system:role:write 的账号显示
  $("role-toolbar").style.display = canRoleWrite() ? "flex" : "none";
  try{
    var data = await api("GET", ROLES_API);
    roleRows = data.items || [];
  }catch(e){
    roleRows = [];
    $("role-list").innerHTML = '<div class="empty" style="padding:40px 0">' + esc(e.message) + "</div>";
    $("perm-box").innerHTML = "";
    return;
  }
  if(!roleRows.some(function(r){ return r.code === curRoleCode; })){
    curRoleCode = roleRows.length ? roleRows[0].code : "";
  }
  renderRoleList();
  await selectRole(curRoleCode);
}

function renderRoleList(){
  var box = $("role-list");
  if(!roleRows.length){
    box.innerHTML = '<div class="empty" style="padding:40px 0">暂无角色</div>';
    return;
  }
  box.innerHTML = roleRows.map(function(r){
    return '<div class="role-item' + (r.code === curRoleCode ? " active" : "") + '" data-role="' + esc(r.code) + '">'
      + '<div class="role-name">' + esc(r.name) + '<span class="role-code">' + esc(r.code) + "</span></div>"
      + '<div class="role-meta">'
      + (r.builtin ? '<span class="tag neutral mini">内置</span>' : '<span class="tag primary mini">自定义</span>')
      + (r.status === 1 ? "" : '<span class="tag danger mini">已停用</span>')
      + "<span>" + esc(r.data_scope) + "</span><span>" + r.perm_count + " 项权限</span><span>" + r.user_count + " 账号</span>"
      + "</div></div>";
  }).join("");
  Array.prototype.forEach.call(box.querySelectorAll("[data-role]"), function(el){
    el.onclick = function(){ selectRole(el.dataset.role); };
  });
}

async function selectRole(code){
  if(!code){ renderRolePerms(); return; }
  curRoleCode = code;
  renderRoleList();
  var seq = ++roleDetailSeq;
  try{
    var data = await api("GET", ROLES_API + "/" + encodeURIComponent(code));
    if(seq !== roleDetailSeq) return;   // 已切换到其他角色，丢弃过期响应
    curRoleDetail = data;
  }catch(e){
    if(seq !== roleDetailSeq) return;
    curRoleDetail = null;
    $("perm-box").innerHTML = '<div class="empty" style="padding:40px 0">加载失败：' + esc(e.message) + "</div>";
    return;
  }
  renderRolePerms();
}

function renderRolePerms(){
  var r = curRoleDetail;
  if(!r){
    $("role-title").textContent = "—";
    $("role-actions").innerHTML = "";
    $("perm-box").innerHTML = '<div class="empty" style="padding:40px 0">请选择左侧角色</div>';
    return;
  }
  var canWrite = canRoleWrite();
  var isAdmin = r.code === "admin" && r.builtin;
  $("role-title").textContent = r.name + "（" + r.code + "）";
  var sel = $("role-scope");
  sel.value = r.data_scope;
  sel.disabled = !canWrite;

  // 自定义角色：具备写权限时在标题行右侧显示「停用/启用」「删除」（原型缺口，按最小方式补齐）
  var actions = "";
  if(canWrite && !r.builtin){
    actions = (r.status === 1
        ? '<button class="tbtn" data-role-act="disable">停用</button>'
        : '<button class="tbtn" data-role-act="enable">启用</button>')
      + '<button class="tbtn danger" data-role-act="delete">删除</button>';
  }
  $("role-actions").innerHTML = actions;
  Array.prototype.forEach.call($("role-actions").querySelectorAll("[data-role-act]"), function(b){
    b.onclick = function(){
      var act = b.dataset.roleAct;
      if(act === "delete"){ deleteRole(r.code); }
      else{ toggleRoleStatus(r.code, act === "disable" ? 0 : 1); }
    };
  });

  var has = {};
  (r.perms || []).forEach(function(p){ has[p] = true; });
  var groups = (permCatalog && permCatalog.groups) || [];
  var h = "";
  groups.forEach(function(g){
    h += '<div class="perm-grp"><div class="perm-grp-title">' + esc(g.group) + '</div><div class="perm-items">';
    g.perms.forEach(function(p){
      var locked = isAdmin && ADMIN_LOCK_PERM_LIST.indexOf(p.code) >= 0;   // admin 管理入口权限：不可取消
      h += '<label class="perm-item"><input type="checkbox" data-perm="' + esc(p.code) + '"'
        + (has[p.code] ? " checked" : "")
        + ((locked || !canWrite) ? " disabled" : "")
        + "><span>" + esc(p.name) + "</span><em>" + esc(p.code) + "</em>"
        + (locked ? "<em>管理入口，不可取消</em>" : "")
        + "</label>";
    });
    h += "</div></div>";
  });
  $("perm-box").innerHTML = h || '<div class="empty" style="padding:40px 0">权限点目录为空</div>';
}

async function saveRolePerms(){
  if(!canRoleWrite()){ showMsg("无操作权限，请联系管理员", "error"); return; }
  var r = curRoleDetail;
  if(!r){ showMsg("请先选择角色", "error"); return; }
  var codes = [];
  $("perm-box").querySelectorAll("input[data-perm]:checked").forEach(function(c){ codes.push(c.getAttribute("data-perm")); });
  var scope = $("role-scope").value;
  btnLoading(this, true, "保存中...");
  try{
    await api("PUT", ROLES_API + "/" + encodeURIComponent(r.code), { perms: codes, data_scope: scope });
    showMsg("角色「" + r.name + "」权限已保存（" + codes.length + " 项）");
    if(ME && ME.user && ME.user.role === r.code){
      // 本人角色被改：ME.perms 在页面生命周期内不刷新，刷新页面使菜单显隐立即对齐
      showMsg("本人权限已变更，页面即将刷新");
      setTimeout(function(){ location.reload(); }, 900);
      return;
    }
    await loadRoles();
  }catch(e){
    showMsg("保存失败：" + e.message, "error");
  }finally{
    btnLoading(this, false, "保存权限");
  }
}

function openRoleModal(){
  $("r-code").value = ""; $("r-name").value = "";
  $("r-scope").value = "SELF"; $("r-remark").value = "";
  openModal("m-role");
}

async function createRole(){
  var code = $("r-code").value.trim();
  var name = $("r-name").value.trim();
  if(!/^[a-z][a-z0-9_]{1,31}$/.test(code)){ showMsg("角色编码需 2-32 位，小写字母开头，仅含小写字母/数字/下划线", "error"); return; }
  if(name.length < 2 || name.length > 32){ showMsg("角色名称需 2-32 位", "error"); return; }
  btnLoading(this, true, "创建中...");
  try{
    var data = await api("POST", ROLES_API, {
      code: code, name: name, data_scope: $("r-scope").value,
      remark: $("r-remark").value.trim() || null, perms: []
    });
    closeModal("m-role");
    showMsg("角色「" + name + "」已创建，请配置权限点后保存");
    curRoleCode = data.code;
    await loadRoles();
  }catch(e){
    showMsg("创建失败：" + e.message, "error");
  }finally{
    btnLoading(this, false, "创建角色");
  }
}

async function toggleRoleStatus(code, status){
  var r = roleRows.filter(function(x){ return x.code === code; })[0];
  if(!r) return;
  var tip = status === 0
    ? "确认停用角色「" + r.name + "」？被账号引用的角色不可停用"
    : "确认启用角色「" + r.name + "」？";
  if(!window.confirm(tip)) return;
  try{
    await api("PUT", ROLES_API + "/" + encodeURIComponent(code), { status: status });
    showMsg("角色「" + r.name + "」" + (status === 0 ? "已停用" : "已启用"));
    await loadRoles();
  }catch(e){
    showMsg((status === 0 ? "停用" : "启用") + "失败：" + e.message, "error");
  }
}

async function deleteRole(code){
  var r = roleRows.filter(function(x){ return x.code === code; })[0];
  if(!r) return;
  if(r.builtin){ showMsg("内置角色不可删除", "error"); return; }
  if(!window.confirm("确认删除自定义角色「" + r.name + "」？编码 " + code + " 删除后不可复用")) return;
  try{
    await api("DELETE", ROLES_API + "/" + encodeURIComponent(code));
    showMsg("角色「" + r.name + "」已删除");
    curRoleCode = "admin";
    await loadRoles();
  }catch(e){
    showMsg("删除失败：" + e.message, "error");
  }
}

$("btn-role-create").onclick = function(){ openRoleModal(); };
$("btn-role-create-save").onclick = createRole;
$("btn-role-save").onclick = saveRolePerms;

/* ================================================================
   数据统计 · 统计看板 + 预警中心（W8）
   ================================================================ */
var statFilterLoaded = false;
var rankPage = 1, rankTotalPages = 1;
var lossPage = 1, lossTotalPages = 1;
var alertPage = 1, alertTotalPages = 1;
var ruleEditId = null;   // null=新建；数字=编辑
var windowRules = [];    // 当前规则列表行

var ALERT_METRIC_LABEL = { new_contact: "新增客户", negative_feedback: "删除/拉黑" };
var ALERT_DIMENSION_LABEL = { store: "门店", member: "成员" };

function canAlertConfig(){
  return !!(ME && ME.perms && ME.perms.indexOf("wecom:alert:config") >= 0);
}

/* ================================================================
   V1.05 FR-ALERT-001：预警闭环处置（W8 / 操作预警 / 朋友圈预警三源共用弹层）
   四态：0 待处置 / 1 已处理(resolved) / 2 已忽略 / 3 已认领
   权限 any-of：wecom:alert:handle 或来源既有处理权限（与后端一致）
   已忽略不允许重开（PRD §3.4）；已处理可重置待处置（W8/操作预警）
   ================================================================ */
function canHandleAlert(extraPerm){
  if(!(ME && ME.perms)) return false;
  if(ME.perms.indexOf("wecom:alert:handle") >= 0) return true;
  return !!(extraPerm && ME.perms.indexOf(extraPerm) >= 0);
}
var _dispCtx = null;   /* { source, row, reload } */
function alertDispTag(st, by, at){
  var main = st === 1 ? '<span class="tag success">已处理</span>'
    : st === 2 ? '<span class="tag neutral">已忽略</span>'
    : st === 3 ? '<span class="tag primary">已认领</span>'
    : '<span class="tag danger" title="待处置预警，请认领后核实处理">待处置</span>';
  return by ? main + '<div class="cell-sub">' + esc(by) + " " + fmtTime(at) + '</div>' : main;
}
/* 操作预警字符串状态（pending/done/ignored/claimed）→ 统一四态 int */
function operDispSt(s){ return s === "done" ? 1 : s === "ignored" ? 2 : s === "claimed" ? 3 : 0; }
/* 行内处置按钮：actions 为该源支持的子集；st=2 已忽略不出现按钮 */
function alertDispOps(st, extraPerm, actions, rowIdx){
  if(!canHandleAlert(extraPerm)) return "—";
  var btns = [];
  function b(act, label){
    btns.push("<button class='tbtn' data-disp='" + act + "' data-ridx='" + rowIdx + "'>" + label + "</button>");
  }
  if(st === 0 && actions.indexOf("claim") >= 0) b("claim", "认领");
  if(st === 0 || st === 3){
    if(actions.indexOf("resolve") >= 0) b("resolve", "处理");
    if(actions.indexOf("ignore") >= 0) b("ignore", "忽略");
  }else if(st === 1 && actions.indexOf("reset") >= 0){
    b("reset", "重置待处置");
  }
  return btns.length ? btns.join(" ") : "—";
}
function bindDispButtons(tb, source, rows, infoFn, reload){
  Array.prototype.forEach.call(tb.querySelectorAll("[data-disp]"), function(btn){
    btn.onclick = function(){
      var r = rows[parseInt(btn.getAttribute("data-ridx"), 10)];
      if(r) openAlertDisp(source, r, infoFn(r), reload);
    };
  });
}
var DISP_ACTIONS = {
  w8: [["claim", "认领（已认领）"], ["resolve", "处理完成（已处理）"], ["ignore", "忽略（必填原因）"], ["reset", "重置待处置"]],
  oper: [["claim", "认领（已认领）"], ["resolve", "处理完成（已处理）"], ["ignore", "忽略（必填原因）"], ["reset", "重置待处置（退回未处理）"]],
  moment: [["claim", "认领（已认领）"], ["resolve", "处理完成（已处理）"], ["ignore", "忽略（必填原因）"]]
};
function openAlertDisp(source, row, infoText, reload){
  _dispCtx = { source: source, row: row, reload: reload };
  $("ad-info").textContent = infoText || ("#" + row.id);
  $("ad-action").innerHTML = DISP_ACTIONS[source].map(function(o){
    return '<option value="' + o[0] + '">' + o[1] + '</option>';
  }).join("");
  $("ad-action").value = "resolve";
  $("ad-note").value = "";
  openModal("m-alertdisp");
}
$("ad-btn-ok").onclick = async function(){
  if(!_dispCtx) return;
  var action = $("ad-action").value;
  var note = ($("ad-note").value || "").trim();
  if(action === "ignore" && !note){ showMsg("忽略必须填写原因", "error"); return; }
  var ctx = _dispCtx;
  try{
    var r;
    if(ctx.source === "w8"){
      /* W8：PUT /alerts/{id}，status int 四态 */
      var smap = { resolve: 1, claim: 3, ignore: 2, reset: 0 };
      r = await api("PUT", ALERTS_API + "/" + ctx.row.id, { status: smap[action], note: note });
    }else if(ctx.source === "oper"){
      /* 操作预警：PATCH /oper-log/alerts/{id}，status str 四态 */
      var omap = { resolve: "done", claim: "claimed", ignore: "ignored", reset: "pending" };
      r = await api("PATCH", OPERALERT_API + "/alerts/" + ctx.row.id, { status: omap[action], note: note });
    }else{
      /* 朋友圈：POST /moments/alerts/{id}/ack，action 枚举 */
      r = await api("POST", MOMENT_API + "/alerts/" + ctx.row.id + "/ack", { action: action, note: note });
    }
    _dispCtx = null;
    closeModal("m-alertdisp");
    showMsg((r && r.message) || "处置完成");
    if(ctx.reload) ctx.reload();
  }catch(e){
    showMsg("处置失败：" + e.message, "error");
  }
};
function canSyncTrigger(){
  return !!(ME && ME.perms && ME.perms.indexOf("wecom:sync:trigger") >= 0);
}

/* 环比徽标：m==null →「新增口径」；上升好坏由 goodWhenUp 决定配色 */
function momBadge(m, goodWhenUp, vs){
  /* 3.1 环比行：▲/▼ 方向 + 语义色（goodWhenUp 决定好坏），无基期渲染「—」，统一等宽数字 */
  if(m == null) return '<span class="mom flat">—</span>';
  var cls = (m >= 0) === goodWhenUp ? "good" : "bad";
  var arrow = m > 0 ? "▲" : (m < 0 ? "▼" : "—");
  return '<span class="mom ' + cls + '">' + arrow + Math.abs(m) + "% vs " + (vs || "昨日") + '</span>';
}

/* ---------- 看板整体加载（W11：双页签——客户群 grp / 成员 mem） ---------- */
var statTab = "grp";   // 当前看板页签（默认「客户群」；页签见 index.html #stat-seg）

function loadStatBoard(){
  loadStatFilterOptions();
  if(statTab === "grp"){
    loadStatGroupTab();
  }else if(statTab === "bench"){
    loadStoreBench();   /* V1.1 FR-BENCH-001：门店横比页签 */
  }else{
    loadStatMemberTab();
  }
}

function loadStatMemberTab(){
  loadStatOverview();
  loadStatTrend();
  loadStoreLoss();
  loadMemberRank();
  loadLossDetail();
}

/* 门店下拉 scope 感知填充：选项来自 groups/store-options（后端按可见域裁剪）；
   store_leader（DEPT 档）单门店时默认锁死本门店（可看不可换）——前端交互约束，
   后端仍以可见域交集兜底（越权传参只会得到空数据） */
function fillStatStoreOptions(sel, items){
  if(!sel) return;
  sel.innerHTML = '<option value="">全部门店</option>';
  (items || []).forEach(function(s){
    var op = document.createElement("option");
    op.value = s.dept_id;
    op.textContent = s.group_count != null ? s.name + "（" + s.group_count + "）" : s.name;
    sel.appendChild(op);
  });
  var level = (ME && ME.user && ME.user.data_scope_effective) || "";
  if(level === "DEPT" && (items || []).length === 1){
    sel.value = String(items[0].dept_id);
    sel.disabled = true;   // 锁定本门店（设计 §8.4：交互约束，非权限边界）
  }else{
    sel.disabled = false;
  }
}

async function loadStatOverview(){
  var days = $("stat-days").value;
  try{
    var data = await api("GET", STAT_API + "/overview?days=" + days);
    // 企业微信行为统计次日才出数：today_data_ready=false 时今日两卡显示「待更新」，
    // 副行改展示「昨日数值 + 昨日较前日环比」（旧后端无该字段时按已出数处理）
    var ready = (data.today_data_ready === undefined) ? true : !!data.today_data_ready;
    // 「今日新增」优先用本地实时口径（跟进关系 add_time 落在今日，随客户增量每 4 小时
    // 刷新；流失没有本地口径，仍等企业微信次日出数）。旧后端无该字段 → 回退原逻辑
    var localNew = (data.today_new_local == null) ? null : data.today_new_local;
    var syncAt = "";
    if(localNew != null && data.today_new_sync_time){
      syncAt = String(data.today_new_sync_time).slice(11, 16);
    }
    // 流失卡片固定展示「昨日」官方值（企业微信只能查到前一天；昨日 vs 前日环比）。
    // 昨日数据由每日 05:00 定时任务入库，00:00~入库前昨日聚合为 0 → 显示「待更新」
    // （判定：昨日新增、流失同时为 0 且本地时间早于 06:00；旧后端无该字段时回退原今日逻辑）
    var hasYesterday = (data.yesterday_loss != null);
    var yesterdayReady = hasYesterday
      && !(!data.yesterday_new && data.yesterday_loss === 0 && new Date().getHours() < 6);
    $("kpi-cust").textContent = data.customer_total;
    $("kpi-follow").textContent = (data.follow_total == null ? "—" : data.follow_total);
    $("kpi-new").textContent = (localNew != null) ? localNew : (ready ? data.today_new : "待更新");
    $("kpi-loss").textContent = hasYesterday
      ? (yesterdayReady ? data.yesterday_loss : "待更新")
      : (ready ? data.today_loss : "待更新");
    $("kpi-total").textContent = data.total_loss;
    $("kpi-new-mom").innerHTML = (localNew != null)
      ? "本地实时" + (syncAt ? "（更新至 " + syncAt + "）" : "")
        + "&nbsp;·&nbsp;较昨日全天 " + (data.yesterday_new == null ? "—" : data.yesterday_new)
        + "&nbsp;" + momBadge(data.mom_new_local, true, "昨日全天")
      : ready
      ? "统计日 " + (data.stat_date || "-") + "&nbsp;" + momBadge(data.mom_new, true)
      : "企业微信次日出数&nbsp;·&nbsp;昨日 " + (data.yesterday_new == null ? "—" : data.yesterday_new)
        + "&nbsp;" + momBadge(data.mom_new_prev, true, "前日");
    $("kpi-loss-mom").innerHTML = hasYesterday
      ? (yesterdayReady
        ? "企业微信官方口径&nbsp;·&nbsp;" + momBadge(data.mom_loss_prev, false, "前日")
        : "企业微信次日出数，每日 05:00 后更新")
      : ready
      ? momBadge(data.mom_loss, false)
      : "企业微信次日出数&nbsp;·&nbsp;昨日 " + (data.yesterday_loss == null ? "—" : data.yesterday_loss)
        + "&nbsp;" + momBadge(data.mom_loss_prev, false, "前日");
  }catch(e){
    $("kpi-cust").textContent = "—"; $("kpi-follow").textContent = "—"; $("kpi-new").textContent = "—";
    $("kpi-loss").textContent = "—"; $("kpi-total").textContent = "—";
    $("kpi-new-mom").textContent = "—"; $("kpi-loss-mom").textContent = "—";
    showMsg("看板加载失败：" + e.message, "error");
  }
}

/* ---------- 趋势（SVG 双序列折线图） ---------- */
async function loadStatTrend(){
  var days = $("stat-days").value;
  var url = STAT_API + "/trend?days=" + days;
  var store = $("stat-trend-store").value;
  var member = $("stat-trend-member").value;
  if(store) url += "&store_dept_id=" + encodeURIComponent(store);
  if(member) url += "&member_userid=" + encodeURIComponent(member);
  try{
    var data = await api("GET", url);
    $("stat-trend-range").textContent = data.start_date + " ~ " + data.end_date;
    renderTrendChart(data.points || []);
  }catch(e){
    $("stat-chart").innerHTML = '<div class="empty" style="padding:40px 0">趋势加载失败：' + esc(e.message) + '</div>';
  }
}

function renderTrendChart(points){
  var el = $("stat-chart");
  var n = points.length;
  if(!n){ el.innerHTML = '<div class="empty" style="padding:40px 0">暂无统计数据——请先执行「同步统计」（需同步触发权限）</div>'; return; }
  var W = 860, H = 220, padL = 44, padR = 14, padT = 14, padB = 26;
  var maxV = 1;
  points.forEach(function(p){ maxV = Math.max(maxV, p.new_contact_cnt, p.negative_feedback_cnt); });
  function X(i){ return padL + (W - padL - padR) * (n === 1 ? 0.5 : i / (n - 1)); }
  function Y(v){ return padT + (H - padT - padB) * (1 - v / maxV); }
  function linePath(key){
    return points.map(function(p, i){ return (i ? "L" : "M") + X(i).toFixed(1) + " " + Y(p[key]).toFixed(1); }).join(" ");
  }
  var grid = "";
  for(var s = 0; s <= 4; s++){
    var v = Math.round(maxV * s / 4), y = Y(v);
    grid += '<line x1="' + padL + '" y1="' + y.toFixed(1) + '" x2="' + (W - padR) + '" y2="' + y.toFixed(1) + '" stroke="var(--border-3)" stroke-width="1"/>'
      + '<text x="' + (padL - 6) + '" y="' + (y + 3.5).toFixed(1) + '" text-anchor="end" font-size="10" fill="var(--text-3)">' + v + '</text>';
  }
  var step = Math.max(1, Math.ceil(n / 10));
  var xlabels = "", dots = "";
  points.forEach(function(p, i){
    if(i % step === 0 || i === n - 1){
      xlabels += '<text x="' + X(i).toFixed(1) + '" y="' + (H - 6) + '" text-anchor="middle" font-size="10" fill="var(--text-3)">' + esc(String(p.stat_date).slice(5)) + '</text>';
    }
    dots += '<circle cx="' + X(i).toFixed(1) + '" cy="' + Y(p.new_contact_cnt).toFixed(1) + '" r="2.5" fill="var(--primary)"/>'
      + '<circle cx="' + X(i).toFixed(1) + '" cy="' + Y(p.negative_feedback_cnt).toFixed(1) + '" r="2.5" fill="var(--danger)"/>';
  });
  /* 悬浮交互层：参考线 + 双序列高亮圆点 + 透明热区（复用 spark 全局委托，色值走令牌对齐新原型） */
  var hover = '<line class="spark-guide" x1="-9" y1="' + padT + '" x2="-9" y2="' + (H - padB) + '" stroke="var(--border-control)" stroke-width="1" stroke-dasharray="3,3" opacity="0"/>'
    + '<circle class="spark-dot" data-si="0" cx="-9" cy="-9" r="3.5" fill="var(--primary)" stroke="#fff" stroke-width="1.2" opacity="0"/>'
    + '<circle class="spark-dot" data-si="1" cx="-9" cy="-9" r="3.5" fill="var(--danger)" stroke="#fff" stroke-width="1.2" opacity="0"/>'
    + '<rect class="trend-overlay" x="' + padL + '" y="' + padT + '" width="' + (W - padL - padR) + '" height="' + (H - padT - padB) + '" fill="transparent"'
    + ' data-dates="' + esc(points.map(function(p){ return String(p.stat_date).slice(5); }).join(",")) + '"'
    + ' data-x="' + points.map(function(p, i){ return X(i).toFixed(1); }).join(",") + '"'
    + ' data-series="' + esc("新增客户|负反馈") + '"'
    + ' data-vals="' + points.map(function(p){ return p.new_contact_cnt; }).join(",") + "|" + points.map(function(p){ return p.negative_feedback_cnt; }).join(",") + '"'
    + ' data-ys="' + points.map(function(p){ return Y(p.new_contact_cnt).toFixed(1); }).join(",") + "|" + points.map(function(p){ return Y(p.negative_feedback_cnt).toFixed(1); }).join(",") + '"'
    + ' data-colors="var(--primary)|var(--danger)"/>';
  el.innerHTML = '<svg viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="xMidYMid meet" role="img" aria-label="新增客户与负反馈趋势图" style="width:100%;height:220px;display:block">'
    + grid + xlabels
    + '<path d="' + linePath("new_contact_cnt") + '" fill="none" stroke="var(--primary)" stroke-width="2" stroke-linejoin="round"/>'
    + '<path d="' + linePath("negative_feedback_cnt") + '" fill="none" stroke="var(--danger)" stroke-width="2" stroke-linejoin="round"/>'
    + dots + hover + '</svg>';
}

/* ---------- 门店流失看板 ---------- */
async function loadStoreLoss(){
  try{
    var data = await api("GET", STAT_API + "/store-loss");
    var tb = $("tb-storeloss");
    var note = $("storeloss-note");
    // 企业微信行为统计次日才出数：today_data_ready=false 时「今日流失」列显示「待更新」，
    // 环比改用「昨日 vs 前日」（旧后端无该字段时按已出数处理）。
    // 「今日新增」为本地实时口径（2026-12-04 起），不受官方出数影响，直接展示。
    var ready = (data.today_data_ready === undefined) ? true : !!data.today_data_ready;
    var pend = '<span class="tag neutral">待更新</span>';
    if(!(data.items || []).length){
      tb.innerHTML = '<tr><td colspan="7"><div class="empty">暂无门店统计数据（需先完成成员统计同步并配置门店映射）</div></td></tr>';
      return;
    }
    if(note){
      note.textContent = ready
        ? "今日 / 昨日新增与流失、流失环比（今日 vs 昨日）、累计流失；新增为本地实时口径，流失为官方口径次日出数；仅统计可见门店"
        : "今日流失企业微信次日更新（约 05:00 入库），下方环比为「昨日 vs 前日」；新增为本地实时口径全天可见；仅统计可见门店";
    }
    tb.innerHTML = data.items.map(function(s){
      return "<tr>"
        + "<td><div class='cell-main'>" + esc(s.store_name || ("部门 #" + s.store_dept_id)) + "</div></td>"
        + "<td class='num'>" + (ready ? s.today_loss : pend) + "</td>"
        + "<td class='num'>" + (s.today_new || 0) + "</td>"   /* 新增=本地实时口径，无需等官方出数 */
        + "<td class='num'>" + (s.yesterday_loss || 0) + "</td>"
        + "<td class='num'>" + (s.yesterday_new || 0) + "</td>"
        + "<td class='num'>" + (ready ? momBadge(s.mom_loss, false, "昨日")
                          : momBadge(s.mom_loss_prev, false, "前日")) + "</td>"
        + "<td class='num'>" + s.total_loss + "</td>"
        + "</tr>";
    }).join("");
  }catch(e){
    $("tb-storeloss").innerHTML = '<tr><td colspan="7"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

/* ---------- 成员排行 ---------- */
async function loadMemberRank(p){
  if(p !== undefined) rankPage = p;
  var url = STAT_API + "/member-rank?page=" + rankPage + "&page_size=10&order_by=" + $("stat-rank-order").value;
  try{
    var data = await api("GET", url);
    rankTotalPages = Math.max(1, Math.ceil(data.total / 10));
    if(rankPage > rankTotalPages){ rankPage = rankTotalPages; return loadMemberRank(); }
    $("rank-total").textContent = "共 " + data.total + " 条";
    $("rank-cur").textContent = rankPage + " / " + rankTotalPages;
    $("rank-prev").disabled = rankPage <= 1;
    $("rank-next").disabled = rankPage >= rankTotalPages;
    var tb = $("tb-memberrank");
    if(!(data.items || []).length){
      tb.innerHTML = '<tr><td colspan="8"><div class="empty">暂无成员统计数据</div></td></tr>';
      return;
    }
    tb.innerHTML = data.items.map(function(r){
      var name = (r.member_name || r.member_userid) + '<div class="cell-sub">' + esc(r.member_userid) + '</div>';
      return "<tr>"
        + "<td>" + name + "</td>"
        + "<td>" + esc(r.store_name || "—") + "</td>"
        + "<td class='num'>" + r.new_contact_cnt + "</td>"
        + "<td class='num'>" + r.negative_feedback_cnt + "</td>"
        + "<td class='num'>" + r.chat_cnt + "</td>"
        + "<td class='num'>" + r.message_cnt + "</td>"
        + "<td class='num'>" + (r.reply_percentage != null ? r.reply_percentage + "%" : "—") + "</td>"
        + "<td class='num'>" + (r.avg_reply_time != null ? r.avg_reply_time + " 分钟" : "—") + "</td>"
        + "</tr>";
    }).join("");
  }catch(e){
    $("tb-memberrank").innerHTML = '<tr><td colspan="8"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

/* ---------- 流失明细 ---------- */
/* 筛选参数串（列表与导出共用；store_dept_id 后端 R2 已支持） */
function _lossDetailQuery(){
  var q = "";
  var kw = $("stat-loss-kw").value.trim();
  if(kw) q += "&keyword=" + encodeURIComponent(kw);
  var member = $("stat-loss-member").value;
  if(member) q += "&member_userid=" + encodeURIComponent(member);
  var store = $("stat-loss-store").value;
  if(store) q += "&store_dept_id=" + encodeURIComponent(store);
  var d1 = $("stat-loss-start").value;
  if(d1) q += "&loss_date_start=" + d1;
  var d2 = $("stat-loss-end").value;
  if(d2) q += "&loss_date_end=" + d2;
  return q;
}
/* 解除原因标签（0025 三态：内部交接 / 员工删除客户 / 未判定）。
   未判定 ≠ 客户删除/拉黑员工——企微无客户级标识，不做伪标识；
   鼠标悬停 title 显示判定依据 match_detail。 */
function lossTypeTag(r){
  var code = r.loss_type_code || "";
  var tip = r.match_detail ? ' title="' + esc(r.match_detail) + '"' : "";
  if(code === "transfer") return "<span class='tag warning'" + tip + ">内部交接</span>";
  if(code === "employee_delete"){
    var weak = r.match_confidence === "medium";
    return "<span class='tag danger'" + tip + ">" + (weak ? "员工删除客户（多候选）" : "员工删除客户") + "</span>";
  }
  return "<span class='tag neutral'" + tip + ">未判定</span>";
}
async function loadLossDetail(p){
  if(p !== undefined) lossPage = p;
  var url = STAT_API + "/loss-detail?page=" + lossPage + "&page_size=10" + _lossDetailQuery();
  try{
    var data = await api("GET", url);
    lossTotalPages = Math.max(1, Math.ceil(data.total / 10));
    if(lossPage > lossTotalPages){ lossPage = lossTotalPages; return loadLossDetail(); }
    $("loss-total").textContent = "共 " + data.total + " 条";
    $("loss-cur").textContent = lossPage + " / " + lossTotalPages;
    $("loss-prev").disabled = lossPage <= 1;
    $("loss-next").disabled = lossPage >= lossTotalPages;
    var tb = $("tb-lossdetail");
    if(!(data.items || []).length){
      tb.innerHTML = '<tr><td colspan="8"><div class="empty">暂无流失明细（解除事件流水口径：内部交接 / 员工删除客户 / 未判定，本地仅记录 11-25 起的解除事件）</div></td></tr>';
      return;
    }
    tb.innerHTML = data.items.map(function(r){
      var name = esc(r.customer_name || "未命名客户") + '<div class="cell-sub">' + esc(maskEuid(r.external_userid)) + '</div>';
      return "<tr>"
        + "<td>" + name + "</td>"
        + "<td>" + esc(maskEuid(r.external_userid)) + "</td>"
        + "<td>" + esc(r.member_name || r.member_userid) + "</td>"
        + "<td>" + esc(r.store_name || "—") + "</td>"
        + "<td>" + lossTypeTag(r) + "</td>"
        + "<td>" + fmtTime(r.loss_date) + "</td>"
        + "<td>" + esc(r.follow_state || "—") + "</td>"
        + "<td>" + fmtTime(r.add_time) + "</td>"
        + "</tr>";
    }).join("");
  }catch(e){
    $("tb-lossdetail").innerHTML = '<tr><td colspan="8"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

/* ---------- 筛选下拉（成员/群主，来自可见域；门店经 scope 感知 store-options） ---------- */
async function loadStatFilterOptions(){
  if(statFilterLoaded) return;
  statFilterLoaded = true;
  try{
    var data = await api("GET", SYNC_API + "/members?page=1&page_size=100&status=1");
    ["stat-trend-member", "stat-loss-member"].forEach(function(id){
      var sel = $(id);
      (data.items || []).forEach(function(m){
        var op = document.createElement("option");
        op.value = m.wecom_userid;
        op.textContent = (m.name || m.wecom_userid) + "（" + m.wecom_userid + "）";
        sel.appendChild(op);
      });
    });
  }catch(e){ /* 筛选选项加载失败不阻塞看板 */ }
  try{
    /* §8.5：门店下钻选项接入 scope 感知 store-options（替换 departments/store-mapping
       来源）；同一份数据同时填充「成员」页签门店下钻与「客户群」页签门店筛选 */
    var data2 = await api("GET", GROUP_API + "/store-options");
    fillStatStoreOptions($("stat-trend-store"), data2.items || []);
    fillStatStoreOptions($("stat-loss-store"), data2.items || []);
    fillStatStoreOptions($("grp-store"), data2.items || []);
    var level = (ME && ME.user && ME.user.data_scope_effective) || "";
    if($("grp-scope-tag")) $("grp-scope-tag").textContent = "数据范围：" + (level || "—");
  }catch(e){ /* 同上 */ }
}

/* ---------- 门店分析（T-1 快照，全部门店平铺；/stats/store-daily 一次请求） ---------- */
/* 从趋势点数组算环比（末点 vs 前一点，%）；prev=0 且 cur>0 时返回 null（无基期） */
function momFromTrend(trend, key){
  if(!trend || trend.length < 2) return undefined;
  var cur = trend[trend.length - 1][key] || 0;
  var prev = trend[trend.length - 2][key] || 0;
  if(prev === 0) return cur > 0 ? null : 0;
  return Math.round((cur - prev) / prev * 100);
}

/* 手写迷你折线 SVG（门店分区近 7 日趋势用；无依赖） */
function sparkSVG(vals, w, h, color, dates, label){
  if(!vals || vals.length < 2) return "";
  var max = Math.max.apply(null, vals), min = Math.min.apply(null, vals);
  if(max === min) max = min + 1;
  var n = vals.length, pad = 3;
  var xs = [], ys = [];
  for(var i = 0; i < n; i++){
    xs.push(pad + i * (w - pad * 2) / (n - 1));
    ys.push(h - pad - (vals[i] - min) * (h - pad * 2) / (max - min));
  }
  var pts = xs.map(function(x, i){ return x.toFixed(1) + "," + ys[i].toFixed(1); }).join(" ");
  var lx = xs[n - 1].toFixed(1), ly = ys[n - 1].toFixed(1);
  /* 悬浮交互层（区间趋势卡）：传入 dates 时追加参考线/圆点/透明热区，鼠标扫过由全局委托更新 */
  var hasHover = dates && dates.length === n;
  var hoverLayer = hasHover
    ? '<line class="spark-guide" x1="-9" y1="' + pad + '" x2="-9" y2="' + (h - pad) + '" stroke="' + color + '" stroke-width="1" stroke-dasharray="3,3" opacity="0"/>'
      + '<circle class="spark-dot" cx="-9" cy="-9" r="3.5" fill="' + color + '" stroke="#fff" stroke-width="1.2" opacity="0"/>'
    : "";
  var overlay = hasHover
    ? '<rect class="spark-overlay" x="0" y="0" width="' + w + '" height="' + h + '" fill="transparent"'
      + ' data-label="' + (label || "") + '"'
      + ' data-dates="' + dates.join(",") + '"'
      + ' data-vals="' + vals.join(",") + '"/>'
    : "";
  return '<svg width="' + w + '" height="' + h + '" viewBox="0 0 ' + w + ' ' + h + '" role="img" aria-label="' + (hasHover && label ? label : "近7日趋势") + "趋势" + '">'
    + '<polyline points="' + pts + '" fill="none" stroke="' + color + '" stroke-width="1.5" stroke-linejoin="round"/>'
    + '<circle cx="' + lx + '" cy="' + ly + '" r="2.5" fill="' + color + '"/>'
    + hoverLayer
    + overlay
    + '</svg>';
}

/* 多序列折线 SVG（门店看板：新增 / 流失 / 净新增 三条同轴；支持负值，含零线）
   series: [{name, vals, color, dash}]  opt: {w, h, yfmt} */
function multiTrendSVG(series, dates, opt){
  if(!series || !series.length || !dates || dates.length < 2) return "";
  opt = opt || {};
  var W = Math.max(300, Number(opt.w) || 1100), H = Math.max(180, Number(opt.h) || 280);
  /* viewBox 宽 = 容器实测像素宽（调用方传入）→ 图形 1:1 渲染，文字不缩放、hover 坐标可直接换算。
     字号与左边距随宽度收缩，窄屏不把 Y 轴标签挤掉。 */
  var FS = W < 560 ? 10 : 11;
  var padL = W < 560 ? 36 : 48, padR = 12, padT = 12, padB = 24;
  var n = dates.length, i, j;
  var all = [0];   /* 强制把 0 纳入值域：净新增为负时零线必须在画布内 */
  for(i = 0; i < series.length; i++){
    var sv = series[i].vals || [];
    for(j = 0; j < sv.length; j++) all.push(Number(sv[j]) || 0);
  }
  var max = Math.max.apply(null, all), min = Math.min.apply(null, all);
  if(max === min){ max = min + 1; }
  /* 刻度用 1/2/5×10^k 整步长：直接拿 min/max 加留白会算出 1,661 / -151 这种看着像 bug 的刻度 */
  function niceStep(span, count){
    var raw = span / count;
    var mag = Math.pow(10, Math.floor(Math.log(raw) / Math.LN10));
    var nz = raw / mag;
    return (nz <= 1 ? 1 : nz <= 2 ? 2 : nz <= 5 ? 5 : 10) * mag;
  }
  var step0 = niceStep(max - min || 1, 4);
  var top = Math.ceil(max / step0) * step0;
  var bot = Math.floor(min / step0) * step0;
  if(top === bot){ top = bot + step0; }
  function X(k){ return padL + k * (W - padL - padR) / (n - 1); }
  function Y(v){ return padT + (top - v) * (H - padT - padB) / (top - bot); }

  /* 网格 + Y 轴刻度（整步长，从 top 递减到 bot） */
  var grid = "", gi = 0, gv;
  for(gv = top; gv >= bot - step0 * 1e-6; gv -= step0){
    var gy = Y(gv).toFixed(1);
    grid += '<line x1="' + padL + '" y1="' + gy + '" x2="' + (W - padR) + '" y2="' + gy + '" stroke="var(--border-3)" stroke-width="1"' + (gi === 0 ? "" : ' stroke-dasharray="3,4"') + '/>';
    grid += '<text x="' + (padL - 6) + '" y="' + (Number(gy) + 3.5).toFixed(1) + '" text-anchor="end" font-size="' + FS + '" fill="var(--text-3)">' + fmtNum(Math.round(gv)) + '</text>';
    gi++;
  }
  /* 零线：值域跨 0 时才画（净新增穿到线下 = 当日客户净流出） */
  if(bot < 0 && top > 0){
    var zy = Y(0).toFixed(1);
    grid += '<line x1="' + padL + '" y1="' + zy + '" x2="' + (W - padR) + '" y2="' + zy + '" stroke="var(--text-3)" stroke-width="1.2"/>';
  }

  /* X 轴日期：点少全显示，点多按步长抽稀。
     首尾用 start/end 锚点贴住绘图区边界，避免 middle 居中时首尾文字被卡片边裁掉（768 宽下 "12-06" 会被切半）。 */
  var step = n <= 8 ? 1 : Math.ceil(n / 8);
  var xlab = "";
  function xl(x, anchor, txt){
    return '<text x="' + (x).toFixed(1) + '" y="' + (H - 7) + '" text-anchor="' + anchor + '" font-size="' + FS + '" fill="var(--text-3)">' + esc(txt) + '</text>';
  }
  for(i = 0; i < n - 1; i += step){
    if(i === 0){ xlab += xl(padL, "start", dates[0]); continue; }
    xlab += xl(X(i), "middle", dates[i]);
  }
  xlab += xl(W - padR, "end", dates[n - 1]);

  /* 各序列折线 + 末点 */
  var paths = "";
  for(i = 0; i < series.length; i++){
    var s = series[i], pts = [], vals = s.vals || [];
    for(j = 0; j < n; j++){
      pts.push(X(j).toFixed(1) + "," + Y(Number(vals[j]) || 0).toFixed(1));
    }
    paths += '<polyline points="' + pts.join(" ") + '" fill="none" stroke="' + s.color + '" stroke-width="' + (s.width || 2)
      + '" stroke-linejoin="round" stroke-linecap="round"' + (s.dash ? ' stroke-dasharray="' + s.dash + '"' : "") + '/>';
    paths += '<circle cx="' + X(n - 1).toFixed(1) + '" cy="' + Y(Number(vals[n - 1]) || 0).toFixed(1) + '" r="3" fill="' + s.color + '" stroke="#fff" stroke-width="1.2"/>';
  }

  /* 悬浮层：竖线 + 三条序列圆点（隐藏待定位）+ 全宽透明热区 */
  var dots = "";
  for(i = 0; i < series.length; i++){
    dots += '<circle class="mt-dot" data-k="' + i + '" cx="-9" cy="-9" r="3.5" fill="' + series[i].color + '" stroke="#fff" stroke-width="1.4" opacity="0"/>';
  }
  var payload = series.map(function(s){ return (s.name || "") + ":" + (s.vals || []).join("|"); }).join(";");
  var hover = '<line class="mt-guide" x1="-9" y1="' + padT + '" x2="-9" y2="' + (H - padB) + '" stroke="var(--text-3)" stroke-width="1" stroke-dasharray="3,3" opacity="0"/>'
    + dots
    + '<rect class="mt-overlay" x="' + padL + '" y="' + padT + '" width="' + (W - padL - padR) + '" height="' + (H - padT - padB) + '" fill="transparent" pointer-events="all"'
    + ' data-payload="' + esc(payload) + '" data-dates="' + esc(dates.join(",")) + '"'
    + ' data-geo="' + padL + "," + padR + "," + padT + "," + padB + "," + W + "," + H + "," + top + "," + bot + '"/>';

  return '<svg class="mt-svg" viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="'
    + esc(series.map(function(s){ return s.name; }).join(" / ")) + '趋势图">'
    + grid + xlab + paths + hover + '</svg>';
}

/* 多序列趋势悬浮：全局委托一次，命中 .mt-overlay 更新竖线/圆点/浮层数值 */
var _mtTip = null, _mtActiveSvg = null;
/* 鼠标离开图表：竖线与圆点必须收回去，否则残留一根虚线挂在图上 */
function _mtClear(){
  if(!_mtActiveSvg) return;
  var g = _mtActiveSvg.querySelector(".mt-guide");
  if(g) g.setAttribute("opacity", 0);
  Array.prototype.forEach.call(_mtActiveSvg.querySelectorAll(".mt-dot"), function(d){
    d.setAttribute("opacity", 0);
  });
  _mtActiveSvg = null;
}
function _mtBindHover(){
  if(_mtTip) return;
  _mtTip = document.createElement("div");
  _mtTip.className = "mt-tip";
  document.body.appendChild(_mtTip);
  document.addEventListener("mousemove", function(ev){
    var t = ev.target;
    if(!(t && t.classList && t.classList.contains("mt-overlay"))){
      _mtClear();
      _mtTip.style.display = "none";
      return;
    }
    var svg = t.ownerSVGElement;
    if(!svg) return;
    var dates = (t.getAttribute("data-dates") || "").split(",");
    var geo = (t.getAttribute("data-geo") || "").split(",").map(Number);
    var payload = (t.getAttribute("data-payload") || "").split(";");
    var n = dates.length;
    if(n < 2 || geo.length < 8) return;
    var padL = geo[0], padR = geo[1], padT = geo[2], padB = geo[3], W = geo[4], H = geo[5], top = geo[6], bot = geo[7];
    /* 屏幕坐标 → viewBox 坐标：用 SVG 自己的 CTM 反变换。
       原来按 W/rect.width 线性换算，一旦视图盒被缩放/居中（preserveAspectRatio 生效），
       绘制区存在水平偏移，竖线会整体偏到光标一侧，表现为「不跟随鼠标」。 */
    var mtx = svg.getScreenCTM();
    if(!mtx) return;
    var pt = svg.createSVGPoint();
    pt.x = ev.clientX;
    pt.y = ev.clientY;
    var vx = pt.matrixTransform(mtx.inverse()).x;
    var idx = Math.round((vx - padL) * (n - 1) / (W - padL - padR));
    if(idx < 0) idx = 0;
    if(idx > n - 1) idx = n - 1;
    /* 竖线连续跟随光标（不是吸附到数据点）：1600 屏点距可达 240px，
       吸附会让竖线离光标差出近一格，用起来像「不跟手」。数值仍取最近数据点。 */
    var gxNum = Math.min(W - padR, Math.max(padL, vx));
    var gx = gxNum.toFixed(1);
    if(_mtActiveSvg && _mtActiveSvg !== svg) _mtClear();
    _mtActiveSvg = svg;
    var guide = svg.querySelector(".mt-guide");
    if(guide){ guide.setAttribute("x1", gx); guide.setAttribute("x2", gx); guide.setAttribute("opacity", 0.75); }
    var rows = ["<b>" + esc(dates[idx]) + "</b>"];
    /* 圆点钉在最近数据点上（cx = X(idx)），竖线连续跟手，两者不混：圆点悬空会误导读数 */
    var dotX = (padL + idx * (W - padL - padR) / (n - 1)).toFixed(1);
    Array.prototype.forEach.call(svg.querySelectorAll(".mt-dot"), function(dot){
      var k = Number(dot.getAttribute("data-k"));
      var seg = payload[k] ? payload[k].split(":") : [];
      var vals = (seg[1] || "").split("|");
      var v = Number(vals[idx]) || 0;
      var cy = (padT + (top - v) * (H - padT - padB) / (top - bot)).toFixed(1);
      dot.setAttribute("cx", dotX);
      dot.setAttribute("cy", cy);
      dot.setAttribute("opacity", 1);
      rows.push((seg[0] || "") + " <b>" + fmtNum(v) + "</b>");
    });
    _mtTip.innerHTML = rows.join("<br>");
    _mtTip.style.display = "block";
    var lx = ev.clientX + 14, ly = ev.clientY + 14;
    if(lx + _mtTip.offsetWidth > window.innerWidth - 8) lx = ev.clientX - _mtTip.offsetWidth - 14;
    if(ly + _mtTip.offsetHeight > window.innerHeight - 8) ly = ev.clientY - _mtTip.offsetHeight - 14;
    _mtTip.style.left = lx + "px";
    _mtTip.style.top = ly + "px";
  });
}

/* ---------- 三线趋势图：按容器实测宽度重建（1:1 viewBox，窗口缩放自动跟随） ---------- */
var _mtState = null, _mtLastW = 0, _mtRO = null, _mtResizeBound = false;
function _mtRender(force){
  var box = document.getElementById("store-mt-wrap");
  if(!box || !_mtState) return;
  var w = Math.floor(box.clientWidth || 0);
  if(w < 60) return;                 /* 页面未显示：等尺寸定稿后再画 */
  if(!force && box.firstChild && Math.abs(w - _mtLastW) < 8) return;
  _mtLastW = w;
  var h = Math.round(w * 0.28);
  if(h < 200) h = 200;
  if(h > 320) h = 320;
  box.innerHTML = multiTrendSVG(_mtState.series, _mtState.dates, { w: w, h: h });
}
function _mtWire(){
  var box = document.getElementById("store-mt-wrap");
  if(!box) return;
  _mtLastW = 0;
  _mtRender(true);
  /* 首次渲染可能发生在视口/字体尚未定稿时（量到的是过渡宽度），下一帧与 load 后各补一次，
     保证首屏量到的是最终容器宽；不依赖单一测量时机。 */
  if(window.requestAnimationFrame) requestAnimationFrame(function(){ _mtRender(true); });
  setTimeout(function(){ _mtRender(false); }, 60);
  if(typeof window.ResizeObserver === "function"){
    if(_mtRO) _mtRO.disconnect();
    _mtRO = new ResizeObserver(function(){
      var w = Math.floor(box.clientWidth || 0);
      if(w < 60) return;
      if(Math.abs(w - _mtLastW) >= 8) _mtRender(true);
    });
    _mtRO.observe(box);
  }
  if(!_mtResizeBound){
    _mtResizeBound = true;
    window.addEventListener("resize", function(){ _mtRender(false); });
  }
}

/* spark 趋势悬浮提示：全局委托一次绑定，命中 .spark-overlay 才显示 */
var _sparkTip = null, _sparkActive = null;
function _sparkHideSpark(svg){
  var guide = svg.querySelector(".spark-guide");
  var dot = svg.querySelector(".spark-dot");
  if(guide) guide.setAttribute("opacity", 0);
  if(dot) dot.setAttribute("opacity", 0);
}
function _sparkBindHover(){
  if(_sparkTip) return;
  _sparkTip = document.createElement("div");
  _sparkTip.className = "spark-tip";
  _sparkTip.style.cssText = "position:fixed;z-index:9999;pointer-events:none;display:none;background:rgba(15,23,42,.88);color:#fff;font-size:12px;line-height:18px;padding:5px 9px;border-radius:4px;white-space:nowrap";
  document.body.appendChild(_sparkTip);
  document.addEventListener("mousemove", function(ev){
    var t = ev.target;
    if(!(t && t.classList && t.classList.contains("spark-overlay"))){
      if(_sparkActive){ _sparkHideSpark(_sparkActive); _sparkActive = null; }
      _sparkTip.style.display = "none";
      return;
    }
    var svg = t.ownerSVGElement;
    var rect = svg.getBoundingClientRect();
    var dates = (t.getAttribute("data-dates") || "").split(",");
    var vals = (t.getAttribute("data-vals") || "").split(",").map(Number);
    if(dates.length !== vals.length || vals.length < 2){ return; }
    var w = Number(svg.getAttribute("width")), h = Number(svg.getAttribute("height"));
    var max = Math.max.apply(null, vals), min = Math.min.apply(null, vals);
    if(max === min) max = min + 1;
    var pad = 3, n = vals.length;
    var i = Math.round((ev.clientX - rect.left - pad) * (n - 1) / (w - pad * 2));
    if(i < 0) i = 0;
    if(i > n - 1) i = n - 1;
    var x = pad + i * (w - pad * 2) / (n - 1);
    var y = h - pad - (vals[i] - min) * (h - pad * 2) / (max - min);
    var guide = svg.querySelector(".spark-guide");
    var dot = svg.querySelector(".spark-dot");
    if(guide){ guide.setAttribute("x1", x); guide.setAttribute("x2", x); guide.setAttribute("opacity", 1); }
    if(dot){ dot.setAttribute("cx", x); dot.setAttribute("cy", y); dot.setAttribute("opacity", 1); }
    if(_sparkActive && _sparkActive !== svg){ _sparkHideSpark(_sparkActive); }
    _sparkActive = svg;
    _sparkTip.innerHTML = esc(dates[i]) + " " + esc(t.getAttribute("data-label") || "") + "：<b>" + fmtNum(vals[i]) + "</b>";
    _sparkTip.style.display = "block";
    var tw = _sparkTip.offsetWidth || 140;
    var left = ev.clientX + 12;
    if(left + tw > window.innerWidth - 8) left = ev.clientX - tw - 12;
    _sparkTip.style.left = left + "px";
    _sparkTip.style.top = Math.max(4, ev.clientY - 36) + "px";
  });
}
_sparkBindHover();
_mtBindHover();

/* ---------- 大趋势图（renderTrendChart / renderGroupTrendChart）悬浮交互 ----------
   全局委托一次绑定，命中 .trend-overlay 热区才生效；viewBox↔屏幕坐标按 getBoundingClientRect
   折算（图形 viewBox 860 宽被 100% 拉伸，preserveAspectRatio=meet 需按 min 比例换算）；
   参考线/高亮圆点/tooltip 复用 spark 体系（.spark-guide / .spark-dot / _sparkTip）。 */
var _chartActive = null;
function _chartHideTrend(svg){
  var guide = svg.querySelector(".spark-guide");
  if(guide) guide.setAttribute("opacity", 0);
  var dots = svg.querySelectorAll(".spark-dot");
  for(var i = 0; i < dots.length; i++){ dots[i].setAttribute("opacity", 0); }
}
function _chartBindHover(){
  if(!_sparkTip) return;
  document.addEventListener("mousemove", function(ev){
    var t = ev.target;
    if(!(t && t.classList && t.classList.contains("trend-overlay"))){
      if(_chartActive){ _chartHideTrend(_chartActive); _chartActive = null; }
      return;
    }
    var svg = t.ownerSVGElement;
    var rect = svg.getBoundingClientRect();
    var vb = svg.viewBox.baseVal;
    var scale = Math.min(rect.width / vb.width, rect.height / vb.height) || 1;
    var ox = rect.left + (rect.width - vb.width * scale) / 2;
    var xs = (t.getAttribute("data-x") || "").split(",").map(Number);
    var n = xs.length;
    if(!n){ return; }
    var x = (ev.clientX - ox) / scale;
    var i = 0, best = Infinity;
    for(var k = 0; k < n; k++){ var d = Math.abs(xs[k] - x); if(d < best){ best = d; i = k; } }
    if(_chartActive && _chartActive !== svg){ _chartHideTrend(_chartActive); }
    _chartActive = svg;
    var guide = svg.querySelector(".spark-guide");
    if(guide){ guide.setAttribute("x1", xs[i]); guide.setAttribute("x2", xs[i]); guide.setAttribute("opacity", 1); }
    var names = (t.getAttribute("data-series") || "").split("|");
    var vals = (t.getAttribute("data-vals") || "").split("|");
    var yss = (t.getAttribute("data-ys") || "").split("|");
    var dates = (t.getAttribute("data-dates") || "").split(",");
    var dots = svg.querySelectorAll(".spark-dot");
    for(var s = 0; s < dots.length; s++){
      var ys = (yss[s] || "").split(",");
      if(ys[i] !== undefined && ys[i] !== ""){
        dots[s].setAttribute("cx", xs[i]);
        dots[s].setAttribute("cy", ys[i]);
        dots[s].setAttribute("opacity", 1);
      }else{
        dots[s].setAttribute("opacity", 0);
      }
    }
    var parts = [];
    for(var j = 0; j < names.length; j++){
      var vj = Number((vals[j] || "").split(",")[i]);
      parts.push(esc(names[j]) + "：<b>" + fmtNum(isNaN(vj) ? 0 : vj) + "</b>");
    }
    _sparkTip.innerHTML = esc(dates[i] || "") + " " + parts.join(" · ");
    _sparkTip.style.display = "block";
    var tw = _sparkTip.offsetWidth || 160;
    var left = ev.clientX + 12;
    if(left + tw > window.innerWidth - 8) left = ev.clientX - tw - 12;
    _sparkTip.style.left = left + "px";
    _sparkTip.style.top = Math.max(4, ev.clientY - 36) + "px";
  });
}
_chartBindHover();

/* ---------- 门店数据分析（每店一个菜单页；/stats/store-daily 单店模式 + 区间筛选） ---------- */
var curStoreDeptId = null;   /* 当前门店页对应的部门 id（筛选变化时复用） */
var storeRange = null;       /* 当前查询区间 {start, end}（ISO 日期，含两端）；null=day 模式 */

function _yesterdayISO(){
  var d = new Date(); d.setDate(d.getDate() - 1);
  return fmtDateISO(d);
}

/* 按周下拉：近 8 周（周一为起点；本周截至昨日；未来周不出现） */
function buildStoreWeekOptions(sel){
  var ys = _yesterdayISO();
  var now = new Date();
  var dow = now.getDay() === 0 ? 7 : now.getDay();   /* 1=周一…7=周日 */
  var monday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - dow + 1);
  var html = "";
  for(var i = 0; i < 8; i++){
    var s = new Date(monday.getFullYear(), monday.getMonth(), monday.getDate() - 7 * i);
    var e = new Date(s.getFullYear(), s.getMonth(), s.getDate() + 6);
    var endISO = fmtDateISO(e);
    if(fmtDateISO(s) > ys) continue;          /* 尚未开始的周不展示 */
    if(endISO > ys) endISO = ys;              /* 本周截断到昨日 */
    html += '<option value="' + fmtDateISO(s) + "|" + endISO + '">'
      + (i === 0 ? "本周 " : (i === 1 ? "上周 " : i + " 周前 "))
      + fmtDateISO(s).slice(5) + " ~ " + endISO.slice(5) + "</option>";
  }
  sel.innerHTML = html;
}

/* 按年下拉：近 3 个整年（本年截至昨日） */
function buildStoreYearOptions(sel){
  var ys = _yesterdayISO();
  var y = new Date().getFullYear();
  var html = "";
  for(var i = 0; i < 3; i++){
    var yy = y - i;
    var endISO = yy + "-12-31";
    if(endISO > ys) endISO = ys;
    html += '<option value="' + yy + '">' + yy + " 年（" + yy + "-01-01 ~ " + endISO.slice(5) + "）</option>";
  }
  sel.innerHTML = html;
}

function _capYesterday(d){                    /* Date → 截断到昨日 */
  var ys = new Date(); ys.setDate(ys.getDate() - 1); ys.setHours(0, 0, 0, 0);
  d = new Date(d); d.setHours(0, 0, 0, 0);
  if(d > ys) d = ys;
  return fmtDateISO(d);
}

function storeMonthRange(val){                /* "YYYY-MM" → 整月（本月截至昨日） */
  var y = parseInt(val.slice(0, 4), 10), m = parseInt(val.slice(5, 7), 10) - 1;
  return { start: fmtDateISO(new Date(y, m, 1)), end: _capYesterday(new Date(y, m + 1, 0)) };
}

function storeYearRange(val){                 /* "YYYY" → 整年（本年截至昨日） */
  return { start: val + "-01-01", end: _capYesterday(new Date(parseInt(val, 10), 11, 31)) };
}

/* 当前 chip 模式 → 查询区间（含两端 ISO） */
function storeRangeFromMode(){
  var mode = $("store-an-title").dataset.rangeMode || "d7";
  var ys = _yesterdayISO();
  if(mode === "d7"){
    var s = new Date(); s.setDate(s.getDate() - 7);   /* 昨日起往前 7 个统计日 */
    return { start: fmtDateISO(s), end: ys };
  }
  if(mode === "week"){
    var v = ($("store-week").value || "").split("|");
    return v.length === 2 ? { start: v[0], end: v[1] } : { start: ys, end: ys };
  }
  if(mode === "month"){
    return $("store-month").value ? storeMonthRange($("store-month").value) : { start: ys, end: ys };
  }
  if(mode === "year"){
    return $("store-year").value ? storeYearRange($("store-year").value) : { start: ys, end: ys };
  }
  return storeRange;   /* custom：应用按钮写入 */
}

async function loadStoreDetail(deptId){
  curStoreDeptId = deptId;
  var wrap = $("store-an-wrap");
  /* 单店模式：查询按门店列过滤，命中 (store_dept_id, stat_date) 索引，避免全门店扫描 */
  var q = "store_dept_id=" + deptId;
  var range = storeRangeFromMode();
  storeRange = range;
  if(range && range.start && range.end){
    q += "&start_date=" + range.start + "&end_date=" + range.end;
  }
  try{
    var data = await api("GET", STAT_API + "/store-daily?" + q);
    $("store-an-date-tag").textContent = data.mode === "range"
      ? ("统计区间 " + data.start_date + " ~ " + data.end_date)
      : ("统计日 " + data.stat_date);
    var it = (data.items || [])[0] || null;
    var name = (DYN_PAGES["store-" + deptId] && DYN_PAGES["store-" + deptId].name) || ("部门 #" + deptId);
    $("store-an-title").textContent = name + " · 门店数据分析";
    renderStoreDetail(it, name, data);
    /* 三区块（成员排行/群主排行/流失明细）：区间 chip 联动，页码重置后并行刷新 */
    resetStoreBlockPages();
    loadStoreBlocks();
    fillSlossMemberOptions();
  }catch(e){
    $("store-an-date-tag").textContent = "统计区间 —";
    wrap.innerHTML = '<div class="empty" style="padding:40px 0">门店数据加载失败：' + esc(e.message) + '</div>';
  }
}

function renderStoreDetail(it, name, data){
  var wrap = $("store-an-wrap");
  if(!it){
    _mtState = null;   /* 清空，防止 ResizeObserver 用上一家门店的数据重绘 */
    wrap.innerHTML = '<div class="empty" style="padding:40px 0">「' + esc(name) + '」暂无门店数据——请先执行成员统计/群统计同步（T-1 口径，当日数据次日落库）</div>';
    return;
  }
  var isRange = data && data.mode === "range";
  var periodLabel = isRange ? "区间合计" : "当日合计";
  /* 12 指标卡：存量快照 2 + 客户流量 2 + 群流量 3 + 群快照 3 + 成员活跃 1 + 回复率 1；
     流量类附环比（区间模式 vs 上一等长周期；单日模式 vs 前一日） */
  var kpis = [
    { label: "客户关系总数", num: fmtNum(it.follow_total), sub2: "有效跟进关系 · 存量快照" },
    { label: "纯客户数", num: fmtNum(it.customer_total), sub2: "按客户去重 · 存量快照" },
    { label: "新增客户", num: fmtNum(it.new_contact), sub2: "关系链口径", mom: isRange ? it.mom_new_contact : momFromTrend(it.trend, "new_contact"), good: true },
    { label: "删除/拉黑", num: fmtNum(it.negative_feedback), sub2: "客户主动解除", mom: isRange ? it.mom_negative_feedback : momFromTrend(it.trend, "negative_feedback"), good: false },
    { label: "新增群数", num: fmtNum(it.new_chat), sub2: periodLabel, mom: isRange ? it.mom_new_chat : momFromTrend(it.trend, "new_chat"), good: true },
    { label: "新增群人数", num: fmtNum(it.new_member), sub2: periodLabel, mom: isRange ? it.mom_new_member : momFromTrend(it.trend, "new_member"), good: true },
    { label: "群消息数", num: fmtNum(it.msg_total), sub2: periodLabel, mom: isRange ? it.mom_msg_total : momFromTrend(it.trend, "msg_total"), good: true },
    { label: "客户群总数", num: fmtNum(it.group_total), sub2: "期末快照" },
    { label: "有消息群", num: fmtNum(it.active_groups), sub2: "期末当日有消息" },
    { label: "群总人数", num: fmtNum(it.member_total), sub2: "期末快照" },
    { label: "活跃成员数", num: fmtNum(it.active_members), sub2: isRange ? "区间内有聊天行为（人次）" : "当日有聊天行为", mom: isRange ? it.mom_active_members : momFromTrend(it.trend, "active_members"), good: true },
    { label: "平均回复率", num: it.reply_percentage == null ? "—" : it.reply_percentage + "%", sub2: "按成员日粒度" }
  ];
  var kpiHtml = kpis.map(function(k){
    var badge = (k.mom === undefined || k.mom === null) ? ""
      : " " + (isRange ? momBadgePeriod(k.mom, k.good) : momBadge(k.mom, k.good, "前日"));
    return '<div class="kpi"><div class="kpi-label">' + esc(k.label) + '</div>'
      + '<div class="kpi-num">' + esc(k.num) + '</div>'
      + '<div class="kpi-sub">' + esc(k.sub2) + badge + '</div></div>';
  }).join("");
  /* 区间趋势（独立门店页放大呈现；后端未带 trend 时整卡隐藏）
     2026-12-07：客户侧由「新增单线」升级为「新增 / 流失 / 净新增」三线同轴，
     净新增 = 新增 − 流失（可为负，图中带零线）；群消息数保留原迷你图 */
  var sparkHtml = "";
  if(it.trend && it.trend.length > 1){
    var nc = it.trend.map(function(p){ return p.new_contact || 0; });
    var loss = it.trend.map(function(p){ return p.negative_feedback || 0; });
    var net = it.trend.map(function(p, i){ return (nc[i] || 0) - (loss[i] || 0); });
    var mg = it.trend.map(function(p){ return p.msg_total || 0; });
    var dates = it.trend.map(function(p){ return String(p.stat_date).slice(5); });
    var sumNc = nc.reduce(function(a, b){ return a + b; }, 0);
    var sumLoss = loss.reduce(function(a, b){ return a + b; }, 0);
    /* 图不在这里拼：插入 DOM 后按容器实测宽度重建（见 _mtRender），保证 viewBox 与像素 1:1 */
    _mtState = {
      series: [
        { name: "新增客户", vals: nc, color: "var(--primary)", width: 2 },
        { name: "流失客户", vals: loss, color: "var(--danger)", width: 2, dash: "5,3" },
        { name: "净新增", vals: net, color: "var(--success)", width: 1.6, dash: "2,4" }
      ],
      dates: dates
    };
    sparkHtml = '<div class="card" style="margin-top:12px">'
      + '<div class="card-hd"><div class="card-title">客户流入流出趋势'
      + '<small>' + esc(dates[0]) + ' ~ ' + esc(dates[dates.length - 1])
      + '，三条曲线同轴；净新增 = 新增 − 流失（可为负，零线以下即净流出）；缺统计日按 0 计</small></div></div>'
      + '<div class="mt-wrap" id="store-mt-wrap"></div>'
      + '<div class="mt-legend">'
      + '<span><i style="border-color:var(--primary)"></i>新增客户 <b>' + fmtNum(sumNc) + '</b></span>'
      + '<span><i style="border-color:var(--danger);border-top-style:dashed"></i>流失客户 <b>' + fmtNum(sumLoss) + '</b></span>'
      + '<span><i style="border-color:var(--success)"></i>净新增 <b>' + fmtNum(sumNc - sumLoss) + '</b></span>'
      + '<span class="mt-legend-hint">合计为区间内逐日加总</span>'
      + '</div>'
      + '<div class="store-spark-row">'
      + '<div class="spark-block"><div class="spark-hd">群消息数 <b>' + fmtNum(mg[mg.length - 1]) + '</b></div>'
      + sparkSVG(mg, 420, 80, "var(--text-3)", dates, "群消息数") + '</div>'
      + '</div></div>';
  }
  wrap.innerHTML = '<div class="card">'
    + '<div class="card-hd"><div class="card-title">' + (isRange ? "区间概览" : "当日概览")
    + '<small>' + esc(name) + (isRange ? " 区间聚合（流量类合计，环比 vs 上一等长周期）" : " 单日快照（T-1）") + '</small></div></div>'
    + '<div class="kpi-grid kpi-5">' + kpiHtml + '</div>'
    + '</div>'
    + sparkHtml
    + storeBlocksHtml();
  /* DOM 就绪后按容器实际宽度绘制趋势图；宽度变化由 ResizeObserver 接管重绘 */
  _mtWire();
}

/* —— 区间筛选事件 —— */
$("store-an-title").dataset.rangeMode = "d7";
buildStoreWeekOptions($("store-week"));
buildMonthOptions($("store-month"));        /* 复用按月公用函数（近 12 整月） */
buildStoreYearOptions($("store-year"));

Array.prototype.forEach.call(document.querySelectorAll('#page-stores .chip[data-range]'), function(chip){
  chip.onclick = function(){
    Array.prototype.forEach.call(document.querySelectorAll('#page-stores .chip[data-range]'), function(c){
      c.classList.toggle("active", c === chip);
    });
    var mode = chip.dataset.range;
    $("store-an-title").dataset.rangeMode = mode;
    /* 按模式显隐下拉/日期输入（week/month/year 选择即查；custom 需点应用） */
    $("store-range-pickers").hidden = (mode === "d7");
    $("store-week").hidden = mode !== "week";
    $("store-month").hidden = mode !== "month";
    $("store-year").hidden = mode !== "year";
    var isCustom = mode === "custom";
    $("store-start").hidden = !isCustom;
    $("store-end").hidden = !isCustom;
    $("btn-store-apply").hidden = !isCustom;
    if(mode !== "custom"){ storeRange = storeRangeFromMode(); }
    if(curStoreDeptId != null){ loadStoreDetail(curStoreDeptId); }
  };
});
$("store-week").onchange = function(){ if(curStoreDeptId != null){ storeRange = storeRangeFromMode(); loadStoreDetail(curStoreDeptId); } };
$("store-month").onchange = function(){ if(curStoreDeptId != null){ storeRange = storeRangeFromMode(); loadStoreDetail(curStoreDeptId); } };
$("store-year").onchange = function(){ if(curStoreDeptId != null){ storeRange = storeRangeFromMode(); loadStoreDetail(curStoreDeptId); } };
$("btn-store-apply").onclick = function(){
  /* 模式分流：非自定义模式下「应用」若因故可见/可触发，等价于按当前模式刷新查询；
     「请选择自定义起止日期」报错仅属于自定义空值场景 */
  if($("store-an-title").dataset.rangeMode !== "custom"){
    storeRange = storeRangeFromMode();
    if(curStoreDeptId != null){ loadStoreDetail(curStoreDeptId); }
    return;
  }
  var s = $("store-start").value, e = $("store-end").value;
  if(!s || !e){ showMsg("请选择自定义起止日期", "error"); return; }
  if(s > e){ showMsg("起始日不能晚于截止日", "error"); return; }
  var days = Math.round((new Date(e) - new Date(s)) / 86400000) + 1;
  if(days > 366){ showMsg("查询区间最长 366 天", "error"); return; }
  storeRange = { start: s, end: e };
  if(curStoreDeptId != null){ loadStoreDetail(curStoreDeptId); }
};

$("btn-store-an-refresh").onclick = function(){ if(curStoreDeptId != null) loadStoreDetail(curStoreDeptId); };

/* ---------- 门店页三区块：成员排行 / 群主排行 / 客户流失明细（R2，区间 chip 联动） ----------
   页面实例自带本店 store_dept_id（curStoreDeptId），三区块只出本店数据、跟随 storeRange；
   表头点击 = 服务端排序（分页下不做前端假排序），member-rank 支持口径+方向，group-owner-rank 仅口径。 */
var storeRank = { page: 1, order: "new_contact", dir: "desc", total: 0, pages: 1 };
var storeOwner = { page: 1, order: "msg", total: 0, pages: 1 };
var storeLoss = { page: 1, total: 0, pages: 1 };
var _slossMembersLoaded = false;
var _storeCsvBuilding = false;

function resetStoreBlockPages(){
  storeRank.page = 1; storeOwner.page = 1; storeLoss.page = 1;
}

function _storeSortTh(label, key, fn, st){
  var arr = st.order === key ? (st.dir === "asc" ? "▲" : "▼") : "";
  return '<th class="sortable" style="cursor:pointer" onclick="' + fn + '(\'' + key + '\')">' + esc(label)
    + '<span class="arr" style="margin-left:2px">' + arr + '</span></th>';
}

function storeBlocksHtml(){
  return '<div class="card" style="margin-top:12px">'
    + '<div class="card-hd"><div class="card-title">成员排行<small>T-1 行为统计区间合计 · 表头点击切换口径/方向 · 跟随页面区间</small></div>'
    + '<div style="display:flex;gap:10px;align-items:center"><span class="tag neutral" id="srank-total">共 0 条</span>'
    + '<button class="btn" onclick="storeExportCsv(\'rank\')">导出 CSV</button></div></div>'
    + '<div class="tbl-wrap"><table class="tbl"><thead><tr>'
    + '<th>#</th><th>成员</th>'
    + _storeSortTh("新增客户", "new_contact", "storeRankSort", storeRank)
    + _storeSortTh("删除/拉黑", "negative_feedback", "storeRankSort", storeRank)
    + _storeSortTh("聊天总数", "chat", "storeRankSort", storeRank)
    + _storeSortTh("消息总数", "message", "storeRankSort", storeRank)
    + _storeSortTh("回复率", "reply", "storeRankSort", storeRank)
    + _storeSortTh("平均回复时长", "reply_time", "storeRankSort", storeRank)
    + '</tr></thead><tbody id="tb-store-rank"><tr><td colspan="8"><div class="empty">加载中…</div></td></tr></tbody></table></div>'
    + '<div class="pager">'
    + '<button class="pg-btn" onclick="storeRankGo(-1)" id="srank-prev">‹</button>'
    + '<span id="srank-cur-page">1 / 1</span>'
    + '<button class="pg-btn" onclick="storeRankGo(1)" id="srank-next">›</button></div>'
    + '</div>'
    + '<div class="card" style="margin-top:12px">'
    + '<div class="card-hd"><div class="card-title">群主排行<small>群统计区间聚合（T-1）· 表头点击切换排序口径 · 跟随页面区间</small></div>'
    + '<div style="display:flex;gap:10px;align-items:center"><span class="tag neutral" id="sown-total">共 0 条</span>'
    + '<button class="btn" onclick="storeExportCsv(\'owner\')">导出 CSV</button></div></div>'
    + '<div class="tbl-wrap"><table class="tbl"><thead><tr>'
    + '<th>#</th><th>群主</th>'
    + _storeSortTh("新增群数", "new_chat", "storeOwnerSort", storeOwner)
    + _storeSortTh("群总数", "chat_total", "storeOwnerSort", storeOwner)
    + _storeSortTh("新增群人数", "new_member", "storeOwnerSort", storeOwner)
    + _storeSortTh("消息数", "msg", "storeOwnerSort", storeOwner)
    + _storeSortTh("有消息群", "active", "storeOwnerSort", storeOwner)
    + '</tr></thead><tbody id="tb-store-owner"><tr><td colspan="7"><div class="empty">加载中…</div></td></tr></tbody></table></div>'
    + '<div class="pager">'
    + '<button class="pg-btn" onclick="storeOwnerGo(-1)" id="sown-prev">‹</button>'
    + '<span id="sown-cur-page">1 / 1</span>'
    + '<button class="pg-btn" onclick="storeOwnerGo(1)" id="sown-next">›</button></div>'
    + '</div>'
    + '<div class="card" style="margin-top:12px">'
    + '<div class="card-hd"><div class="card-title">客户流失明细<small>本店成员跟进行 · 流失=本地解除口径（发现时间近似），官方口径 T-1 · 跟随页面区间</small></div>'
    + '<div style="display:flex;gap:10px;align-items:center"><span class="tag neutral" id="sloss-total">共 0 条</span>'
    + '<button class="btn" onclick="storeExportCsv(\'loss\')">导出 CSV</button></div></div>'
    + '<div class="filters">'
    + '<div class="fl"><label>客户名</label><input class="inp w160" id="sloss-kw" placeholder="客户名关键字"></div>'
    + '<div class="fl"><label>跟进成员</label><select class="sel w160" id="sloss-member"><option value="">全部成员</option></select></div>'
    + '<button class="btn btn-primary" onclick="storeLossSearch()">查询</button>'
    + '<button class="btn" onclick="storeLossReset()">重置</button>'
    + '</div>'
    + '<div class="tbl-wrap"><table class="tbl"><thead><tr>'
    + '<th style="min-width:140px">客户</th><th>跟进成员</th><th>解除原因</th><th>解除时间</th><th>跟进状态</th><th>添加时间</th>'
    + '</tr></thead><tbody id="tb-store-loss"><tr><td colspan="6"><div class="empty">加载中…</div></td></tr></tbody></table></div>'
    + '<div class="pager">'
    + '<button class="pg-btn" onclick="storeLossGo(-1)" id="sloss-prev">‹</button>'
    + '<span id="sloss-cur-page">1 / 1</span>'
    + '<button class="pg-btn" onclick="storeLossGo(1)" id="sloss-next">›</button></div>'
    + '</div>';
}

function _storeRangeQuery(){
  var r = storeRange || storeRangeFromMode();
  return (r && r.start && r.end) ? "&start_date=" + r.start + "&end_date=" + r.end : "";
}

function loadStoreBlocks(){
  if(curStoreDeptId == null) return;
  loadStoreRankBlock();
  loadStoreOwnerBlock();
  loadStoreLossBlock();
}

/* —— 成员排行（6 口径 + 方向） —— */
async function loadStoreRankBlock(){
  if(curStoreDeptId == null) return;
  var url = STAT_API + "/member-rank?page=" + storeRank.page + "&page_size=10"
    + "&order_by=" + storeRank.order + "&order_dir=" + storeRank.dir
    + "&store_dept_id=" + curStoreDeptId + _storeRangeQuery();
  try{
    var data = await api("GET", url);
    storeRank.total = data.total || 0;
    storeRank.pages = Math.max(1, Math.ceil(storeRank.total / 10));
    if(storeRank.page > storeRank.pages){ storeRank.page = storeRank.pages; return loadStoreRankBlock(); }
    $("srank-total").textContent = "共 " + storeRank.total + " 条";
    $("srank-cur-page").textContent = storeRank.page + " / " + storeRank.pages;
    $("srank-prev").disabled = storeRank.page <= 1;
    $("srank-next").disabled = storeRank.page >= storeRank.pages;
    var tb = $("tb-store-rank");
    if(!(data.items || []).length){
      tb.innerHTML = '<tr><td colspan="8"><div class="empty">该区间暂无数据</div></td></tr>';
      return;
    }
    tb.innerHTML = data.items.map(function(r, i){
      var rank = (storeRank.page - 1) * 10 + i + 1;
      return "<tr>"
        + "<td>" + rank + "</td>"
        + '<td><span class="cell-main">' + esc(r.member_name || r.member_userid)
        + (r.member_name ? '<span class="cell-sub" style="margin:0 0 0 2px">' + esc(r.member_userid) + '</span>' : '') + '</span></td>'
        + "<td>" + fmtNum(r.new_contact_cnt) + "</td>"
        + "<td>" + fmtNum(r.negative_feedback_cnt) + "</td>"
        + "<td>" + fmtNum(r.chat_cnt) + "</td>"
        + "<td>" + fmtNum(r.message_cnt) + "</td>"
        + "<td>" + (r.reply_percentage != null ? r.reply_percentage + "%" : "—") + "</td>"
        + "<td>" + (r.avg_reply_time != null ? r.avg_reply_time + " 分钟" : "—") + "</td>"
        + "</tr>";
    }).join("");
    /* 排序列箭头（重建表头箭头标记） */
    Array.prototype.forEach.call(document.querySelectorAll("th.sortable"), function(th){
      var oc = th.getAttribute("onclick") || "";
      if(oc.indexOf("storeRankSort") !== 0 && oc.indexOf("storeRankSort") < 0) return;
      var m = oc.match(/storeRankSort\('([^']+)'\)/);
      if(!m) return;
      var arr = th.querySelector(".arr");
      if(arr) arr.textContent = m[1] === storeRank.order ? (storeRank.dir === "asc" ? "▲" : "▼") : "";
    });
  }catch(e){
    $("tb-store-rank").innerHTML = '<tr><td colspan="8"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}
function storeRankSort(key){
  if(storeRank.order === key){ storeRank.dir = storeRank.dir === "asc" ? "desc" : "asc"; }
  else { storeRank.order = key; storeRank.dir = "desc"; }
  storeRank.page = 1;
  loadStoreRankBlock();
}
function storeRankGo(d){
  var p = storeRank.page + d;
  if(p < 1 || p > storeRank.pages) return;
  storeRank.page = p;
  loadStoreRankBlock();
}

/* —— 群主排行（5 口径，后端无方向参数恒降序） —— */
async function loadStoreOwnerBlock(){
  if(curStoreDeptId == null) return;
  var url = STAT_API + "/group-owner-rank?page=" + storeOwner.page + "&page_size=10"
    + "&order_by=" + storeOwner.order
    + "&store_dept_id=" + curStoreDeptId + _storeRangeQuery();
  try{
    var data = await api("GET", url);
    storeOwner.total = data.total || 0;
    storeOwner.pages = Math.max(1, Math.ceil(storeOwner.total / 10));
    if(storeOwner.page > storeOwner.pages){ storeOwner.page = storeOwner.pages; return loadStoreOwnerBlock(); }
    $("sown-total").textContent = "共 " + storeOwner.total + " 条";
    $("sown-cur-page").textContent = storeOwner.page + " / " + storeOwner.pages;
    $("sown-prev").disabled = storeOwner.page <= 1;
    $("sown-next").disabled = storeOwner.page >= storeOwner.pages;
    var tb = $("tb-store-owner");
    if(!(data.items || []).length){
      tb.innerHTML = '<tr><td colspan="7"><div class="empty">该区间暂无数据</div></td></tr>';
      return;
    }
    tb.innerHTML = data.items.map(function(r, i){
      var rank = (storeOwner.page - 1) * 10 + i + 1;
      var owner = r.owner_name || r.owner_userid;
      return "<tr>"
        + "<td>" + rank + "</td>"
        + '<td><span class="cell-main">' + esc(owner)
        + (r.owner_name ? '<span class="cell-sub" style="margin:0 0 0 2px">' + esc(r.owner_userid) + '</span>' : '') + '</span></td>'
        + "<td>" + fmtNum(r.new_chat_cnt) + "</td>"
        + "<td>" + fmtNum(r.chat_total) + "</td>"
        + "<td>" + fmtNum(r.new_member_cnt) + "</td>"
        + "<td>" + fmtNum(r.msg_total) + "</td>"
        + "<td>" + fmtNum(r.active_chat_cnt) + "</td>"
        + "</tr>";
    }).join("");
    Array.prototype.forEach.call(document.querySelectorAll("th.sortable"), function(th){
      var oc = th.getAttribute("onclick") || "";
      if(oc.indexOf("storeOwnerSort") < 0) return;
      var m = oc.match(/storeOwnerSort\('([^']+)'\)/);
      if(!m) return;
      var arr = th.querySelector(".arr");
      if(arr) arr.textContent = m[1] === storeOwner.order ? "▼" : "";
    });
  }catch(e){
    $("tb-store-owner").innerHTML = '<tr><td colspan="7"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}
function storeOwnerSort(key){
  storeOwner.order = key;
  storeOwner.page = 1;
  loadStoreOwnerBlock();
}
function storeOwnerGo(d){
  var p = storeOwner.page + d;
  if(p < 1 || p > storeOwner.pages) return;
  storeOwner.page = p;
  loadStoreOwnerBlock();
}

/* —— 客户流失明细（区间 → 解除时间；关键字/成员筛选） —— */
function storeLossFilterQuery(){
  var q = "";
  var kw = ($("sloss-kw") && $("sloss-kw").value || "").trim();
  if(kw) q += "&keyword=" + encodeURIComponent(kw);
  var member = $("sloss-member") ? $("sloss-member").value : "";
  if(member) q += "&member_userid=" + encodeURIComponent(member);
  return q;
}
async function loadStoreLossBlock(){
  if(curStoreDeptId == null) return;
  var r = storeRange || storeRangeFromMode();
  var dateQ = (r && r.start && r.end) ? "&loss_date_start=" + r.start + "&loss_date_end=" + r.end : "";
  var url = STAT_API + "/loss-detail?page=" + storeLoss.page + "&page_size=10"
    + "&store_dept_id=" + curStoreDeptId + dateQ + storeLossFilterQuery();
  try{
    var data = await api("GET", url);
    storeLoss.total = data.total || 0;
    storeLoss.pages = Math.max(1, Math.ceil(storeLoss.total / 10));
    if(storeLoss.page > storeLoss.pages){ storeLoss.page = storeLoss.pages; return loadStoreLossBlock(); }
    $("sloss-total").textContent = "共 " + storeLoss.total + " 条";
    $("sloss-cur-page").textContent = storeLoss.page + " / " + storeLoss.pages;
    $("sloss-prev").disabled = storeLoss.page <= 1;
    $("sloss-next").disabled = storeLoss.page >= storeLoss.pages;
    var tb = $("tb-store-loss");
    if(!(data.items || []).length){
      tb.innerHTML = '<tr><td colspan="6"><div class="empty">该区间暂无流失明细（解除事件流水口径：内部交接 / 员工删除客户 / 未判定）</div></td></tr>';
      return;
    }
    tb.innerHTML = data.items.map(function(r){
      return "<tr>"
        + '<td>' + esc(r.customer_name || "未命名客户") + '<div class="cell-sub">' + esc(maskEuid(r.external_userid)) + '</div></td>'
        + "<td>" + esc(r.member_name || r.member_userid) + "</td>"
        + "<td>" + lossTypeTag(r) + "</td>"
        + "<td>" + fmtTime(r.loss_date) + "</td>"
        + "<td>" + esc(r.follow_state || "—") + "</td>"
        + "<td>" + fmtTime(r.add_time) + "</td>"
        + "</tr>";
    }).join("");
  }catch(e){
    $("tb-store-loss").innerHTML = '<tr><td colspan="6"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}
function storeLossSearch(){ storeLoss.page = 1; loadStoreLossBlock(); }
function storeLossReset(){
  $("sloss-kw").value = "";
  $("sloss-member").value = "";
  storeLoss.page = 1;
  loadStoreLossBlock();
}
function storeLossGo(d){
  var p = storeLoss.page + d;
  if(p < 1 || p > storeLoss.pages) return;
  storeLoss.page = p;
  loadStoreLossBlock();
}

/* —— 流失筛选成员下拉（一次性填充，来自可见域成员） —— */
async function fillSlossMemberOptions(){
  if(_slossMembersLoaded) return;
  _slossMembersLoaded = true;
  try{
    var data = await api("GET", SYNC_API + "/members?page=1&page_size=100&status=1");
    var sel = $("sloss-member");
    if(!sel) { _slossMembersLoaded = false; return; }
    (data.items || []).forEach(function(m){
      var op = document.createElement("option");
      op.value = m.wecom_userid;
      op.textContent = (m.name || m.wecom_userid) + "（" + m.wecom_userid + "）";
      sel.appendChild(op);
    });
  }catch(e){ _slossMembersLoaded = false; }
}

/* —— CSV 导出（当前排序全量，循环拉页；BOM 兼容 Excel 中文） —— */
function _downloadCsv(name, headers, rows){
  var escCell = function(c){
    var s = (c === null || c === undefined) ? "" : String(c);
    return /[",\n\r]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
  };
  var lines = [headers.map(escCell).join(",")].concat(
    rows.map(function(r){ return r.map(escCell).join(","); })
  );
  var blob = new Blob(["\ufeff" + lines.join("\r\n")], { type: "text/csv;charset=utf-8" });
  var a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = name;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
}
async function storeExportCsv(kind){
  if(curStoreDeptId == null || _storeCsvBuilding) return;
  _storeCsvBuilding = true;
  try{
    var storeName = ($("store-an-title").textContent || "门店").split(" · ")[0];
    var rangeTag = (storeRange && storeRange.start ? storeRange.start + "~" + storeRange.end : "all");
    var headers, rows = [], page = 1, total = 0;
    while(true){
      var url;
      if(kind === "rank"){
        url = STAT_API + "/member-rank?page=" + page + "&page_size=100"
          + "&order_by=" + storeRank.order + "&order_dir=" + storeRank.dir
          + "&store_dept_id=" + curStoreDeptId + _storeRangeQuery();
      } else if(kind === "owner"){
        url = STAT_API + "/group-owner-rank?page=" + page + "&page_size=100"
          + "&order_by=" + storeOwner.order
          + "&store_dept_id=" + curStoreDeptId + _storeRangeQuery();
      } else {
        url = STAT_API + "/loss-detail?page=" + page + "&page_size=100"
          + "&store_dept_id=" + curStoreDeptId
          + ((storeRange && storeRange.start) ? "&loss_date_start=" + storeRange.start + "&loss_date_end=" + storeRange.end : "")
          + storeLossFilterQuery();
      }
      var data = await api("GET", url);
      total = data.total || 0;
      (data.items || []).forEach(function(r){
        if(kind === "rank"){
          rows.push([r.member_name || r.member_userid, r.member_userid, r.new_contact_cnt,
            r.negative_feedback_cnt, r.chat_cnt, r.message_cnt,
            r.reply_percentage != null ? r.reply_percentage + "%" : "",
            r.avg_reply_time != null ? r.avg_reply_time : ""]);
        } else if(kind === "owner"){
          rows.push([r.owner_name || r.owner_userid, r.owner_userid, r.new_chat_cnt, r.chat_total,
            r.new_member_cnt, r.msg_total, r.active_chat_cnt]);
        } else {
          rows.push([r.customer_name || "未命名客户", r.external_userid,
            r.member_name || r.member_userid, r.member_userid,
            r.loss_type || "", r.match_detail || "",
            r.loss_date || "", r.follow_state || "", r.add_time || ""]);
        }
      });
      if(page * 100 >= total || !(data.items || []).length) break;
      page++;
    }
    if(!rows.length) { showMsg("该区间暂无数据可导出", "error"); return; }
    var heads = {
      rank: ["成员", "userid", "新增客户", "删除/拉黑", "聊天总数", "消息总数", "回复率", "平均回复时长(秒)"],
      owner: ["群主", "userid", "新增群数", "群总数", "新增群人数", "消息数", "有消息群"],
      loss: ["客户名", "external_userid", "跟进成员", "跟进成员userid", "解除原因", "判定依据", "解除时间", "跟进状态", "添加时间"]
    }[kind];
    var names = { rank: "成员排行", owner: "群主排行", loss: "客户流失明细" }[kind];
    _downloadCsv(storeName + "_" + names + "_" + rangeTag + ".csv", heads, rows);
    showMsg("已导出 " + rows.length + " 条", "success");
  }catch(e){
    showMsg("导出失败：" + esc(e.message), "error");
  } finally {
    _storeCsvBuilding = false;
  }
}

/* ---------- 看板事件 ---------- */
$("btn-stat-sync").onclick = async function(){
  if(!canSyncTrigger()){ showMsg("无同步触发权限", "error"); return; }
  var d = $("stat-sync-date").value;
  var url = SYNC_API + "/stats" + (d ? "?stat_date=" + d : "");
  btnLoading(this, true, "触发中...");
  try{
    var data = await api("POST", url, {});
    showMsg(data.message || "统计同步任务已开始后台执行");
  }catch(e){
    showMsg("触发失败：" + e.message, "error");
  }finally{
    btnLoading(this, false, "同步统计");
  }
};
$("btn-stat-refresh").onclick = function(){ loadStatBoard(); };
$("btn-trend-apply").onclick = function(){ loadStatOverview(); loadStatTrend(); };
$("btn-rank-apply").onclick = function(){ rankPage = 1; loadMemberRank(); };
$("btn-loss-search").onclick = function(){ lossPage = 1; loadLossDetail(); };
$("stat-loss-kw").addEventListener("keydown", function(e){ if(e.key === "Enter"){ lossPage = 1; loadLossDetail(); } });
$("btn-loss-reset").onclick = function(){
  $("stat-loss-kw").value = ""; $("stat-loss-member").value = "";
  $("stat-loss-store").value = "";
  $("stat-loss-start").value = ""; $("stat-loss-end").value = "";
  lossPage = 1; loadLossDetail(); showMsg("筛选条件已重置");
};
$("rank-prev").onclick = function(){ if(rankPage > 1){ rankPage--; loadMemberRank(); } };
$("rank-next").onclick = function(){ if(rankPage < rankTotalPages){ rankPage++; loadMemberRank(); } };
$("loss-prev").onclick = function(){ if(lossPage > 1){ lossPage--; loadLossDetail(); } };
$("loss-next").onclick = function(){ if(lossPage < lossTotalPages){ lossPage++; loadLossDetail(); } };

/* ================================================================
   W11：客户群统计页签（92133，视觉基准 docs/demo_group_stat_dashboard.html）
   四区块：指标卡 / 每日趋势 / 门店对比 / 群主排行；门店筛选联动全部区块
   ================================================================ */
var grpRankPage = 1, grpRankTotalPages = 1;
var grpRankOrder = "new_chat";   // 当前排序列（与排序下拉/表头联动）
var GRP_METRIC_KEY = { new_chat: "new_chat_cnt", new_member: "new_member_cnt", msg: "msg_total" };
var GRP_METRIC_LABEL = { new_chat: "新增群数", new_member: "新增群人数", msg: "群消息数" };

function fmtNum(v){
  return (v == null ? 0 : Number(v)).toLocaleString();
}

/* 区间环比徽标（本区间 vs 上一等长周期；无基期 → 「新增」口径） */
function momBadgePeriod(m, goodWhenUp){
  /* 3.1 环比行：同上（上一等长周期口径） */
  if(m == null) return '<span class="mom flat">—</span>';
  var cls = (m >= 0) === goodWhenUp ? "good" : "bad";
  var arrow = m > 0 ? "▲" : (m < 0 ? "▼" : "—");
  return '<span class="mom ' + cls + '">' + arrow + Math.abs(m) + '% vs 上一周期</span>';
}

function fmtDateISO(d){
  function p(n){ return n < 10 ? "0" + n : "" + n; }
  return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate());
}

/* 按月筛选公用：给 select 填充近 12 个整月 option（value="YYYY-MM"，从当前月倒推） */
function buildMonthOptions(sel){
  var now = new Date();
  var html = '<option value="">按月</option>';
  for(var i = 0; i < 12; i++){
    var d = new Date(now.getFullYear(), now.getMonth() - i, 1);
    var key = d.getFullYear() + "-" + (d.getMonth() + 1 < 10 ? "0" : "") + (d.getMonth() + 1);
    html += '<option value="' + key + '">' + key + '</option>';
  }
  sel.innerHTML = html;
}

/* 按月筛选公用：按 "YYYY-MM" 填充起止日期输入框（本地时间计算）；月末晚于今天截断为今天，
   endCapYesterday=true 时再截断为昨日（统计看板 T-1 口径，列表页传 false） */
function applyMonthRange(val, startElId, endElId, endCapYesterday){
  if(!val) return;
  var y = parseInt(val.slice(0, 4), 10), m = parseInt(val.slice(5, 7), 10) - 1;
  var start = new Date(y, m, 1);
  var end = new Date(y, m + 1, 0);            /* 该月最后一天 */
  var today = new Date();
  var yesterday = new Date(); yesterday.setDate(yesterday.getDate() - 1);
  if(end > today) end = today;                /* 当前月：截止今天 */
  if(endCapYesterday && end > yesterday) end = yesterday;  /* T-1：截止昨日 */
  $(startElId).value = fmtDateISO(start);
  $(endElId).value = fmtDateISO(end);
}

/* 区间查询参数：自定义起止优先，否则取激活 chip 的近 N 天（T-1 截止昨日） */
function grpRangeQuery(){
  var s = $("grp-date-start").value, e = $("grp-date-end").value;
  if(s && e) return "start_date=" + s + "&end_date=" + e;
  var chip = document.querySelector("#stat-tab-grp .chip.active");
  var days = chip ? +chip.dataset.days : 30;
  return "days=" + days;
}

/* 排行查询区间（group-owner-rank 用 start_date/end_date；T-1 截止昨日） */
function grpRankRangeQuery(){
  var s = $("grp-date-start").value, e = $("grp-date-end").value;
  if(s && e) return "start_date=" + s + "&end_date=" + e;
  var chip = document.querySelector("#stat-tab-grp .chip.active");
  var days = chip ? +chip.dataset.days : 30;
  var end = new Date(); end.setDate(end.getDate() - 1);
  var start = new Date(end.getTime()); start.setDate(start.getDate() - (days - 1));
  return "start_date=" + fmtDateISO(start) + "&end_date=" + fmtDateISO(end);
}

function loadStatGroupTab(){
  loadGroupOverview();
  loadGroupTrend();
  loadGroupOwnerRank();
}

/* ---------- 指标卡 ---------- */
async function loadGroupOverview(){
  var url = STAT_API + "/group-overview?" + grpRangeQuery();
  var store = $("grp-store").value;
  if(store) url += "&store_dept_id=" + encodeURIComponent(store);
  try{
    var data = await api("GET", url);
    $("kpi-g-total").textContent = fmtNum(data.chat_total);
    $("kpi-g-new").textContent = fmtNum(data.new_chat_cnt);
    $("kpi-g-member").textContent = fmtNum(data.new_member_cnt);
    $("kpi-g-msg").textContent = fmtNum(data.msg_total);
    $("kpi-g-active").textContent = fmtNum(data.active_chat_cnt);
    $("kpi-g-new-mom").innerHTML = data.start_date + " ~ " + data.end_date + "&nbsp;" + momBadgePeriod(data.mom_new_chat, true);
    $("kpi-g-member-mom").innerHTML = momBadgePeriod(data.mom_new_member, true);
  }catch(e){
    ["kpi-g-total", "kpi-g-new", "kpi-g-member", "kpi-g-msg", "kpi-g-active"].forEach(function(id){
      $(id).textContent = "—";
    });
    $("kpi-g-new-mom").textContent = "加载失败：" + e.message;
    $("kpi-g-member-mom").textContent = "";
  }
}

/* ---------- 每日趋势（SVG 面积图；主指标 + 新增群数时副序列新增群人数） ---------- */
async function loadGroupTrend(){
  var url = STAT_API + "/group-trend?" + grpRangeQuery();
  var store = $("grp-store").value;
  if(store) url += "&store_dept_id=" + encodeURIComponent(store);
  try{
    var data = await api("GET", url);
    renderGroupTrendChart(data.points || []);
    renderGroupStoreCmp(data.stores || []);
  }catch(e){
    $("grp-trend").innerHTML = '<div class="empty" style="padding:40px 0">趋势加载失败：' + esc(e.message) + '</div>';
    $("grp-store-cmp").innerHTML = '<div class="empty" style="padding:40px 0">加载失败：' + esc(e.message) + '</div>';
  }
}

function renderGroupTrendChart(points){
  var el = $("grp-trend");
  var n = points.length;
  if(!n){
    el.innerHTML = '<div class="empty" style="padding:40px 0">暂无客户群统计数据——请先执行「同步群统计」（T-1 口径，当日数据次日可查）</div>';
    return;
  }
  var metric = $("grp-trend-metric").value;             // new_chat / new_member / msg
  var key = GRP_METRIC_KEY[metric];
  var secondary = metric === "new_chat" ? "new_member_cnt" : null;  // 新增群数主序 + 新增群人数副轴（同 demo）
  var W = 860, H = 240, padL = 46, padR = secondary ? 46 : 14, padT = 14, padB = 26;
  var maxV = 1, maxV2 = 1;
  points.forEach(function(p){
    maxV = Math.max(maxV, p[key] || 0);
    if(secondary) maxV2 = Math.max(maxV2, p[secondary] || 0);
  });
  maxV = Math.ceil(maxV * 1.1); maxV2 = Math.ceil(maxV2 * 1.1);
  function X(i){ return padL + (W - padL - padR) * (n === 1 ? 0.5 : i / (n - 1)); }
  function Y(v){ return H - padB - (H - padT - padB) * (v / maxV); }
  function Y2(v){ return H - padB - (H - padT - padB) * (v / maxV2); }
  var svg = '<svg viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="xMidYMid meet" role="img" aria-label="客户群趋势图" style="width:100%;height:240px;display:block">';
  for(var s = 0; s <= 4; s++){
    var v = maxV * s / 4, y = Y(v);
    svg += '<line x1="' + padL + '" y1="' + y.toFixed(1) + '" x2="' + (W - padR) + '" y2="' + y.toFixed(1) + '" stroke="var(--border-3)" stroke-width="1"/>'
      + '<text x="' + (padL - 6) + '" y="' + (y + 3.5).toFixed(1) + '" text-anchor="end" font-size="10" fill="var(--text-3)">' + (v >= 1000 ? (v / 1000).toFixed(1) + "k" : Math.round(v)) + '</text>';
  }
  if(secondary){
    for(var s2 = 0; s2 <= 4; s2++){
      var v2 = maxV2 * s2 / 4, y2 = Y2(v2);
      svg += '<text x="' + (W - padR + 6) + '" y="' + (y2 + 3.5).toFixed(1) + '" text-anchor="start" font-size="10" fill="var(--success)">' + Math.round(v2) + '</text>';
    }
  }
  var step = Math.max(1, Math.ceil(n / 10));
  points.forEach(function(p, i){
    if(i % step === 0 || i === n - 1){
      svg += '<text x="' + X(i).toFixed(1) + '" y="' + (H - 6) + '" text-anchor="middle" font-size="10" fill="var(--text-3)">' + esc(String(p.stat_date).slice(5)) + '</text>';
    }
  });
  var pts = points.map(function(p, i){ return X(i).toFixed(1) + "," + Y(p[key] || 0).toFixed(1); }).join(" ");
  svg += '<polygon points="' + X(0).toFixed(1) + "," + (H - padB) + " " + pts + " " + X(n - 1).toFixed(1) + "," + (H - padB) + '" fill="var(--primary)" opacity="0.10"/>';
  svg += '<polyline points="' + pts + '" fill="none" stroke="var(--primary)" stroke-width="2" stroke-linejoin="round"/>';
  if(secondary){
    var pts2 = points.map(function(p, i){ return X(i).toFixed(1) + "," + Y2(p[secondary] || 0).toFixed(1); }).join(" ");
    svg += '<polyline points="' + pts2 + '" fill="none" stroke="var(--text-3)" stroke-width="1.6" stroke-dasharray="4 3"/>';
  }
  svg += '<circle cx="' + X(n - 1).toFixed(1) + '" cy="' + Y(points[n - 1][key] || 0).toFixed(1) + '" r="3.5" fill="var(--primary)"/>';
  svg += '<text x="' + (X(n - 1) - 4).toFixed(1) + '" y="' + (Y(points[n - 1][key] || 0) - 8).toFixed(1) + '" text-anchor="end" font-size="11" fill="var(--primary)" font-weight="600">' + fmtNum(points[n - 1][key]) + '</text>';
  /* 悬浮交互层：参考线 + 主/副轴序列高亮圆点 + 透明热区（复用 spark 全局委托） */
  var seriesNames = GRP_METRIC_LABEL[metric] + (secondary ? "|新增群人数（副轴）" : "");
  var seriesVals = points.map(function(p){ return p[key] || 0; }).join(",") + (secondary ? "|" + points.map(function(p){ return p[secondary] || 0; }).join(",") : "");
  var seriesYs = points.map(function(p, i){ return Y(p[key] || 0).toFixed(1); }).join(",") + (secondary ? "|" + points.map(function(p, i){ return Y2(p[secondary] || 0).toFixed(1); }).join(",") : "");
  var seriesColors = "var(--primary)" + (secondary ? "|var(--text-3)" : "");
  svg += '<line class="spark-guide" x1="-9" y1="' + padT + '" x2="-9" y2="' + (H - padB) + '" stroke="var(--border-control)" stroke-width="1" stroke-dasharray="3,3" opacity="0"/>'
    + '<circle class="spark-dot" data-si="0" cx="-9" cy="-9" r="3.5" fill="var(--primary)" stroke="#fff" stroke-width="1.2" opacity="0"/>'
    + (secondary ? '<circle class="spark-dot" data-si="1" cx="-9" cy="-9" r="3.5" fill="var(--text-3)" stroke="#fff" stroke-width="1.2" opacity="0"/>' : '')
    + '<rect class="trend-overlay" x="' + padL + '" y="' + padT + '" width="' + (W - padL - padR) + '" height="' + (H - padT - padB) + '" fill="transparent"'
    + ' data-dates="' + esc(points.map(function(p){ return String(p.stat_date).slice(5); }).join(",")) + '"'
    + ' data-x="' + points.map(function(p, i){ return X(i).toFixed(1); }).join(",") + '"'
    + ' data-series="' + esc(seriesNames) + '"'
    + ' data-vals="' + seriesVals + '"'
    + ' data-ys="' + seriesYs + '"'
    + ' data-colors="' + seriesColors + '"/>';
  svg += '</svg>';
  var legend = '<div class="chart-legend"><span><i class="ldot" style="background:var(--primary)"></i>' + GRP_METRIC_LABEL[metric] + '</span>'
    + (secondary ? '<span><i class="ldot" style="background:var(--success)"></i>新增群人数（副轴）</span>' : '') + '</div>';
  el.innerHTML = svg + legend;
}

/* ---------- 门店对比（横向条形，区间合计按值降序；选门店时隐藏） ---------- */
function renderGroupStoreCmp(stores){
  var host = $("grp-store-cmp");
  if($("grp-store").value){
    host.innerHTML = '<div class="empty" style="padding:30px 0">已选择具体门店，门店对比隐藏（单门店无对比意义）；切换「全部门店」可查看横向对比。</div>';
    return;
  }
  if(!(stores || []).length){
    host.innerHTML = '<div class="empty" style="padding:40px 0">暂无门店维度数据（回填未完成或可见域内无数据）</div>';
    return;
  }
  var metric = $("grp-cmp-metric").value;               // new_chat / msg
  var key = GRP_METRIC_KEY[metric];
  var items = stores.slice().sort(function(a, b){ return (b[key] || 0) - (a[key] || 0); });
  var mx = Math.max(1, items[0][key] || 0);
  host.innerHTML = items.map(function(it){
    var w = Math.max(1.5, (it[key] || 0) / mx * 100);
    return '<div class="hbar-row" title="' + esc(it.store_name || ("部门 #" + it.store_dept_id)) + "：" + fmtNum(it[key]) + '"><span class="nm" title="' + esc(it.store_name) + '">' + esc(it.store_name || ("部门 #" + it.store_dept_id)) + '</span>'
      + '<span class="track"><span class="fill" style="width:' + w.toFixed(1) + '%"></span></span>'
      + '<span class="vv">' + fmtNum(it[key]) + '</span></div>';
  }).join("") + '<div class="tip" style="margin-top:10px">指标：' + GRP_METRIC_LABEL[metric] + ' · 区间合计 · 按值降序（仅可见门店）</div>';
}

/* ---------- 群主排行 ---------- */
async function loadGroupOwnerRank(p){
  if(p !== undefined) grpRankPage = p;
  var url = STAT_API + "/group-owner-rank?page=" + grpRankPage + "&page_size=10"
    + "&order_by=" + grpRankOrder + "&" + grpRankRangeQuery();
  var store = $("grp-store").value;
  if(store) url += "&store_dept_id=" + encodeURIComponent(store);
  try{
    var data = await api("GET", url);
    grpRankTotalPages = Math.max(1, Math.ceil(data.total / 10));
    if(grpRankPage > grpRankTotalPages){ grpRankPage = grpRankTotalPages; return loadGroupOwnerRank(); }
    $("grank-total").textContent = "共 " + data.total + " 条";
    $("grank-cur").textContent = grpRankPage + " / " + grpRankTotalPages;
    $("grank-prev").disabled = grpRankPage <= 1;
    $("grank-next").disabled = grpRankPage >= grpRankTotalPages;
    var tb = $("tb-grouprank");
    if(!(data.items || []).length){
      tb.innerHTML = '<tr><td colspan="8"><div class="empty">当前筛选范围无数据（可见域为空或该门店无群主）</div></td></tr>';
      return;
    }
    tb.innerHTML = data.items.map(function(r, i){
      var rank = (grpRankPage - 1) * 10 + i + 1;
      var medal = rank === 1 ? "🥇 " : rank === 2 ? "🥈 " : rank === 3 ? "🥉 " : "";
      var owner = (r.owner_name || r.owner_userid);
      var ownerCell = '<span class="cell-main"><span class="mini-ava">' + esc((owner || "?").charAt(0)) + '</span>' + medal + esc(owner)
        + (r.owner_name ? '<span class="cell-sub" style="margin:0 0 0 2px">' + esc(r.owner_userid) + '</span>' : '') + '</span>';
      return "<tr>"
        + "<td>" + rank + "</td>"
        + "<td>" + ownerCell + "</td>"
        + "<td><span class='tag neutral'>" + esc(r.store_name || "—") + "</span></td>"
        + "<td class='num'>" + fmtNum(r.chat_total) + "</td>"
        + "<td class='num'>" + fmtNum(r.new_chat_cnt) + "</td>"
        + "<td class='num'>" + fmtNum(r.new_member_cnt) + "</td>"
        + "<td class='num'>" + fmtNum(r.msg_total) + "</td>"
        + "<td class='num'>" + fmtNum(r.active_chat_cnt) + "</td>"
        + "</tr>";
    }).join("");
    // 排序列箭头
    Array.prototype.forEach.call(document.querySelectorAll("#grp-rank-tbl th.sortable"), function(th){
      var arr = th.querySelector(".arr");
      if(arr) arr.textContent = th.dataset.k === grpRankOrder ? "▼" : "";
    });
  }catch(e){
    $("tb-grouprank").innerHTML = '<tr><td colspan="8"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

/* ---------- 门店横比（V1.1 FR-BENCH-001：/stats/store-bench 窗口 [T-N, T-1] 四域区间合计） ---------- */
/* 自然月 → ISO 起止（W42：T-1 口径，当月截止昨日）；与「范围」互斥（选月时禁用范围） */
function _benchMonthRange(val){
  var y = parseInt(val.slice(0, 4), 10), m = parseInt(val.slice(5, 7), 10) - 1;
  var start = new Date(y, m, 1), end = new Date(y, m + 1, 0);   /* 该月首日/末日 */
  var yday = new Date(); yday.setDate(yday.getDate() - 1);
  if(end > yday) end = yday;                                    /* T-1 出数：当月截止昨日 */
  return { s: fmtDateISO(start), e: fmtDateISO(end) };
}
async function loadStoreBench(){
  var ob = $("bench-order").value || "new_contact";
  var od = $("bench-dir").value || "desc";
  var month = $("bench-month").value;
  var url = STAT_API + "/store-bench?order_by=" + ob + "&order_dir=" + od;
  if(month){
    var r = _benchMonthRange(month);
    url += "&start_date=" + r.s + "&end_date=" + r.e;
  }else{
    url += "&days=" + ($("bench-days").value || "30");
  }
  $("tb-bench").innerHTML = '<tr><td colspan="15"><div class="empty">加载中…</div></td></tr>';
  try{
    var data = await api("GET", url);
    $("bench-range").textContent = "窗口 " + data.start_date + " ~ " + data.end_date
      + "（" + (month ? "自然月 " + month + " · " : "") + "T-1 口径）· " + (data.items || []).length + " 家门店；排名 1 为当前口径最强";
    var rows = (data.items || []).map(function(it, i){
      return "<tr>"
        + "<td class='num'>" + (i + 1) + "</td>"
        + "<td>" + esc(it.store_name || ("门店 " + it.store_dept_id)) + "</td>"
        + "<td class='num'>" + fmtNum(it.new_contact_cnt) + "</td>"
        + "<td class='num'>" + momBadgePeriod(it.mom_new, true) + "</td>"
        + "<td class='num'>" + fmtNum(it.net_cnt) + "</td>"
        + "<td class='num'>" + fmtNum(it.loss_cnt) + "</td>"
        + "<td class='num'>" + momBadgePeriod(it.mom_loss, false) + "</td>"
        + "<td class='num'>" + fmtNum(it.total_loss) + "</td>"
        + "<td class='num'>" + fmtNum(it.chat_cnt) + "</td>"
        + "<td class='num'>" + fmtNum(it.message_cnt) + "</td>"
        + "<td class='num'>" + (it.reply_percentage == null ? "—" : it.reply_percentage + "%") + "</td>"
        + "<td class='num'>" + fmtNum(it.group_new_cnt) + "</td>"
        + "<td class='num'>" + fmtNum(it.group_new_member_cnt) + "</td>"
        + "<td class='num'>" + fmtNum(it.moment_delivered_cnt) + "</td>"
        + "<td class='num'>" + (it.deliver_rate == null ? "—" : it.deliver_rate + "%") + "</td>"
        + "</tr>";
    }).join("");
    $("tb-bench").innerHTML = rows || '<tr><td colspan="15"><div class="empty">暂无可见门店</div></td></tr>';
  }catch(e){
    $("tb-bench").innerHTML = '<tr><td colspan="15"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}
buildMonthOptions($("bench-month"));   /* W42：门店横比自然月下拉 */
$("bench-month").onchange = function(){ $("bench-days").disabled = !!this.value; loadStoreBench(); };
$("bench-days").onchange = function(){ if(this.value && $("bench-month").value) $("bench-month").value = ""; loadStoreBench(); };
$("bench-order").onchange = function(){ loadStoreBench(); };
$("bench-dir").onchange = function(){ loadStoreBench(); };
$("btn-bench-refresh").onclick = function(){ loadStoreBench(); };

/* ---------- 客户群页签事件 ---------- */
Array.prototype.forEach.call(document.querySelectorAll("#stat-seg .seg-item"), function(t){
  t.onclick = function(){
    Array.prototype.forEach.call(document.querySelectorAll("#stat-seg .seg-item"), function(x){ x.classList.remove("active"); });
    t.classList.add("active");
    statTab = t.dataset.tab;
    $("stat-tab-grp").style.display = statTab === "grp" ? "" : "none";
    $("stat-tab-mem").style.display = statTab === "mem" ? "" : "none";
    $("stat-tab-bench").style.display = statTab === "bench" ? "" : "none";
    loadStatBoard();
  };
});
Array.prototype.forEach.call(document.querySelectorAll("#stat-tab-grp .chip"), function(c){
  c.onclick = function(){
    Array.prototype.forEach.call(document.querySelectorAll("#stat-tab-grp .chip"), function(x){ x.classList.remove("active"); });
    c.classList.add("active");
    $("grp-date-start").value = "";   // 快捷范围清空自定义起止
    $("grp-date-end").value = "";
    grpRankPage = 1;
    loadStatGroupTab();
  };
});
/* 按月筛选：选中月份自动填充起止日期（T-1 截止昨日）、取消全部快捷 chip 并触发统计查询 */
buildMonthOptions($("grp-month"));
$("grp-month").onchange = function(){
  applyMonthRange(this.value, "grp-date-start", "grp-date-end", true);
  if(!this.value) return;
  Array.prototype.forEach.call(document.querySelectorAll("#stat-tab-grp .chip"), function(x){ x.classList.remove("active"); });
  grpRankPage = 1;
  loadStatGroupTab();
};
$("btn-grp-apply").onclick = function(){
  var s = $("grp-date-start").value, e = $("grp-date-end").value;
  if(s && !e || !s && e){ showMsg("自定义日期需同时填写起止（跨度 ≤180 天）", "error"); return; }
  if(s && e && s > e){ showMsg("起始日期不得晚于截止日期", "error"); return; }
  grpRankPage = 1;
  loadStatGroupTab();
};
$("grp-store").onchange = function(){
  grpRankPage = 1;
  loadStatGroupTab();
};
$("grp-trend-metric").onchange = function(){ loadGroupTrend(); };
$("grp-cmp-metric").onchange = function(){
  var lbl = this.value === "new_chat" ? "新增群数 · 区间合计" : "群消息数 · 区间合计";
  $("grp-cmp-metric-lbl").textContent = lbl;
  loadGroupTrend();   // 重取门店序列并按新指标重渲染
};
$("grp-rank-order").onchange = function(){
  grpRankOrder = this.value;
  grpRankPage = 1;
  loadGroupOwnerRank();
};
Array.prototype.forEach.call(document.querySelectorAll("#grp-rank-tbl th.sortable"), function(th){
  th.onclick = function(){
    grpRankOrder = th.dataset.k;
    $("grp-rank-order").value = grpRankOrder;
    grpRankPage = 1;
    loadGroupOwnerRank();
  };
});
$("grank-prev").onclick = function(){ if(grpRankPage > 1){ grpRankPage--; loadGroupOwnerRank(); } };
$("grank-next").onclick = function(){ if(grpRankPage < grpRankTotalPages){ grpRankPage++; loadGroupOwnerRank(); } };
$("btn-grp-refresh").onclick = function(){ loadStatGroupTab(); };
$("btn-grp-sync").onclick = async function(){
  if(!canSyncTrigger()){ showMsg("无同步触发权限", "error"); return; }
  var d = $("grp-sync-date").value;
  var url = SYNC_API + "/stats-group" + (d ? "?stat_date=" + d : "");
  btnLoading(this, true, "触发中...");
  try{
    var data = await api("POST", url, {});
    showMsg(data.message || "客户群统计同步任务已开始后台执行");
  }catch(e){
    showMsg("触发失败：" + e.message, "error");
  }finally{
    btnLoading(this, false, "同步群统计");
  }
};

/* ================================================================
   数据统计 · 预警中心（规则 CRUD + 记录列表/处理 + 手动评估）
   ================================================================ */
function loadAlertCenter(){
  loadAlertRules();
  loadAlertRecords();
  // 无配置权限：隐藏规则卡片与操作按钮（后端仍强制校验）
  if(!canAlertConfig()){
    $("card-rules").style.display = "none";
  }else{
    $("card-rules").style.display = "";
  }
}

function rulePeriodLabel(r){
  return r.stat_period === "n_days" ? ("近 " + (r.stat_period_n || "?") + " 日") : "当日";
}

async function loadAlertRules(){
  if(!canAlertConfig()){
    $("tb-rules").innerHTML = '<tr><td colspan="9"><div class="empty">无预警配置权限（仅管理员/运营经理可维护规则）</div></td></tr>';
    return;
  }
  try{
    var data = await api("GET", ALERT_RULES_API);
    windowRules = data.items || [];
    var tb = $("tb-rules");
    if(!windowRules.length){
      tb.innerHTML = '<tr><td colspan="9"><div class="empty">暂无预警规则——点击右上角「新建规则」配置</div></td></tr>';
      return;
    }
    tb.innerHTML = windowRules.map(function(r, i){
      var ops = "<button class='tbtn' data-redit='" + i + "'>编辑</button>";
      ops += r.status === 1
        ? " <button class='tbtn' data-rtoggle='" + r.id + "'>停用</button>"
        : " <button class='tbtn' data-rtoggle='" + r.id + "'>启用</button>";
      ops += " <button class='tbtn danger' data-rdel='" + r.id + "'>删除</button>";
      var scope = (r.scope && r.scope.length) ? esc(r.scope.join("、")) : "全部范围";
      var targets = (r.notify_targets && r.notify_targets.length)
        ? (r.notify_targets.indexOf("*") >= 0 ? "全员" : esc(r.notify_targets.join("、"))) : "—";
      return "<tr>"
        + "<td>" + esc(r.rule_name) + "</td>"
        + "<td>" + esc(ALERT_METRIC_LABEL[r.metric] || r.metric) + "</td>"
        + "<td>" + esc(ALERT_DIMENSION_LABEL[r.dimension] || r.dimension) + "</td>"
        + "<td>" + esc(r.compare) + " " + r.threshold + "</td>"
        + "<td>" + esc(rulePeriodLabel(r)) + "</td>"
        + "<td title='" + esc(scope) + "'>" + (scope.length > 18 ? esc(scope.slice(0, 18)) + "…" : scope) + "</td>"
        + "<td title='" + esc(targets) + "'>" + (targets.length > 18 ? esc(targets.slice(0, 18)) + "…" : targets) + "</td>"
        + "<td>" + (r.status === 1 ? '<span class="tag success">启用</span>' : '<span class="tag neutral">停用</span>') + "</td>"
        + "<td>" + ops + "</td>"
        + "</tr>";
    }).join("");
    Array.prototype.forEach.call(tb.querySelectorAll("[data-redit]"), function(b){
      b.onclick = function(){ openRuleModal(windowRules[parseInt(b.dataset.redit, 10)]); };
    });
    Array.prototype.forEach.call(tb.querySelectorAll("[data-rtoggle]"), function(b){
      b.onclick = function(){ toggleAlertRule(parseInt(b.dataset.rtoggle, 10)); };
    });
    Array.prototype.forEach.call(tb.querySelectorAll("[data-rdel]"), function(b){
      b.onclick = function(){
        var id = parseInt(b.dataset.rdel, 10);
        var found = null;
        windowRules.forEach(function(r){ if(r.id === id) found = r; });
        if(found && confirm("确认删除规则「" + found.rule_name + "」？历史预警记录将保留快照。")){
          deleteAlertRule(id);
        }
      };
    });
  }catch(e){
    $("tb-rules").innerHTML = '<tr><td colspan="9"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

function openRuleModal(rule){
  ruleEditId = rule ? rule.id : null;
  $("rule-modal-title").textContent = rule ? "编辑预警规则" : "新建预警规则";
  $("r-name").value = rule ? rule.rule_name : "";
  $("r-metric").value = rule ? rule.metric : "negative_feedback";
  $("r-dimension").value = rule ? rule.dimension : "store";
  $("r-compare").value = rule ? (rule.compare || ">=") : ">=";
  $("r-threshold").value = rule ? rule.threshold : "";
  $("r-period").value = rule ? (rule.stat_period || "day") : "day";
  $("r-period-n").value = (rule && rule.stat_period_n != null) ? rule.stat_period_n : "";
  $("r-scope").value = (rule && rule.scope) ? rule.scope.join("\n") : "";
  $("r-targets").value = (rule && rule.notify_targets) ? rule.notify_targets.join("\n") : "";
  $("r-status").classList.toggle("on", rule ? rule.status === 1 : true);
  openModal("m-rule");
}

$("r-status").onclick = function(){ this.classList.toggle("on"); };

function _ruleBodyFromForm(){
  var threshold = $("r-threshold").value.trim();
  if(threshold === ""){ showMsg("请填写阈值", "error"); return null; }
  var period = $("r-period").value;
  var periodN = $("r-period-n").value.trim();
  if(period === "n_days" && periodN === ""){ showMsg("近 N 日周期需填写 N（2-180）", "error"); return null; }
  var scopeLines = $("r-scope").value.split("\n").map(function(s){ return s.trim(); }).filter(Boolean);
  var targetLines = $("r-targets").value.split("\n").map(function(s){ return s.trim(); }).filter(Boolean);
  if(!targetLines.length){ showMsg("请至少填写一个通知对象（或 * 全员）", "error"); return null; }
  return {
    rule_name: $("r-name").value.trim(),
    metric: $("r-metric").value,
    dimension: $("r-dimension").value,
    threshold: parseInt(threshold, 10),
    compare: $("r-compare").value,
    stat_period: period,
    stat_period_n: period === "n_days" ? parseInt(periodN, 10) : null,
    scope: scopeLines.length ? scopeLines : null,
    notify_targets: targetLines,
    status: $("r-status").classList.contains("on") ? 1 : 0
  };
}

$("btn-rule-save").onclick = async function(){
  if(!canAlertConfig()){ showMsg("无预警配置权限", "error"); return; }
  var body = _ruleBodyFromForm();
  if(!body) return;
  btnLoading(this, true, "保存中...");
  try{
    if(ruleEditId == null){
      await api("POST", ALERT_RULES_API, body);
      showMsg("预警规则已创建");
    }else{
      await api("PUT", ALERT_RULES_API + "/" + ruleEditId, body);
      showMsg("预警规则已更新");
    }
    closeModal("m-rule");
    loadAlertRules();
  }catch(e){
    showMsg("保存失败：" + e.message, "error");
  }finally{
    btnLoading(this, false, "保存规则");
  }
};

$("btn-rule-new").onclick = function(){
  if(!canAlertConfig()){ showMsg("无预警配置权限", "error"); return; }
  openRuleModal(null);
};

async function toggleAlertRule(id){
  var found = null;
  windowRules.forEach(function(r){ if(r.id === id) found = r; });
  if(!found) return;
  var nextStatus = found.status === 1 ? 0 : 1;
  try{
    await api("PUT", ALERT_RULES_API + "/" + id, {
      rule_name: found.rule_name, metric: found.metric, dimension: found.dimension,
      threshold: found.threshold, compare: found.compare, stat_period: found.stat_period,
      stat_period_n: found.stat_period_n, scope: found.scope || null,
      notify_targets: found.notify_targets || [], status: nextStatus
    });
    showMsg(nextStatus === 1 ? "规则已启用" : "规则已停用（不再评估）");
    loadAlertRules();
  }catch(e){
    showMsg("操作失败：" + e.message, "error");
  }
}

async function deleteAlertRule(id){
  try{
    await api("DELETE", ALERT_RULES_API + "/" + id);
    showMsg("规则已删除（历史记录保留快照）");
    loadAlertRules();
  }catch(e){
    showMsg("删除失败：" + e.message, "error");
  }
}

$("btn-alert-eval").onclick = async function(){
  if(!canAlertConfig()){ showMsg("无预警配置权限", "error"); return; }
  btnLoading(this, true, "评估中...");
  try{
    var data = await api("POST", ALERT_RULES_API + "/evaluate", {});
    showMsg(data.message || ("评估完成：新生成 " + data.created + " 条"));
    loadAlertRecords();
  }catch(e){
    showMsg("评估失败：" + e.message, "error");
  }finally{
    btnLoading(this, false, "立即评估");
  }
};

/* ---------- 预警记录 ---------- */
async function loadAlertRecords(p){
  if(p !== undefined) alertPage = p;
  var url = ALERTS_API + "?page=" + alertPage + "&page_size=10";
  var st = $("alert-status").value;
  if(st) url += "&status=" + st;
  var d1 = $("alert-date-start").value;
  if(d1) url += "&hit_date_start=" + d1;
  var d2 = $("alert-date-end").value;
  if(d2) url += "&hit_date_end=" + d2;
  try{
    var data = await api("GET", url);
    alertTotalPages = Math.max(1, Math.ceil(data.total / 10));
    if(alertPage > alertTotalPages){ alertPage = alertTotalPages; return loadAlertRecords(); }
    $("alert-total").textContent = "共 " + data.total + " 条";
    $("alert-cur").textContent = alertPage + " / " + alertTotalPages;
    $("alert-prev").disabled = alertPage <= 1;
    $("alert-next").disabled = alertPage >= alertTotalPages;
    $("alert-unread").textContent = data.unread;
    var tb = $("tb-alerts");
    if(!(data.items || []).length){
      tb.innerHTML = '<tr><td colspan="9"><div class="empty">暂无预警记录</div></td></tr>';
      return;
    }
    tb.innerHTML = (data.items || []).map(function(r, i){
      var dimLabel = (r.dimension === "store" ? "门店 " : "成员 ") + (r.dimension_name || r.dimension_key);
      var metric = r.metric ? (ALERT_METRIC_LABEL[r.metric] || r.metric) : "—";
      var hitCell = esc(metric) + " <b>" + r.hit_value + "</b> " + esc(r.compare || ">=") + " " + esc(r.threshold != null ? String(r.threshold) : "—");
      /* V1.05：四态展示 + 处置操作走共用弹层（wecom:alert:handle 或 alert:config） */
      var statusCell = alertDispTag(r.status, r.handle_user, r.handle_time);
      var ops = alertDispOps(r.status, "wecom:alert:config", ["claim", "resolve", "ignore", "reset"], i);
      return "<tr>"
        + "<td>" + esc(r.rule_name) + "</td>"
        + "<td>" + esc(metric) + "</td>"
        + "<td>" + esc(dimLabel) + "</td>"
        + "<td>" + hitCell + "</td>"
        + "<td>" + esc(String(r.hit_date)) + "</td>"
        + "<td>" + esc(r.period_key === "day" ? "当日" : ("窗口 " + r.period_key)) + "</td>"
        + "<td>" + statusCell + "</td>"
        + "<td>" + fmtTime(r.create_time) + "</td>"
        + "<td>" + ops + "</td>"
        + "</tr>";
    }).join("");
    bindDispButtons(tb, "w8", data.items, function(r){
      return r.rule_name + "｜" + (r.dimension === "store" ? "门店 " : "成员 ") + (r.dimension_name || r.dimension_key)
        + "｜命中日 " + r.hit_date;
    }, loadAlertRecords);
  }catch(e){
    $("tb-alerts").innerHTML = '<tr><td colspan="9"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

/* V1.05：handleAlertRecord 已由共用处置弹层（openAlertDisp）替代 */

$("btn-alert-search").onclick = function(){ alertPage = 1; loadAlertRecords(); };
$("btn-alert-reset").onclick = function(){
  $("alert-status").value = ""; $("alert-date-start").value = ""; $("alert-date-end").value = "";
  alertPage = 1; loadAlertRecords(); showMsg("筛选条件已重置");
};
$("btn-alert-refresh").onclick = function(){ loadAlertRecords(); };
$("alert-prev").onclick = function(){ if(alertPage > 1){ alertPage--; loadAlertRecords(); } };
$("alert-next").onclick = function(){ if(alertPage < alertTotalPages){ alertPage++; loadAlertRecords(); } };

/* ================================================================
   W9 客户分配/转移 + 获客活码
   - 待分配池：离职成员（status=0）名下客户/群（行级由后端注入）
   - 分配向导：离职分配 / 在职转接 / 群转移，逐项结果如实回显
   - 转移记录：逐项留痕（含企微逐客户 errcode）
   - 获客活码：CRUD 写回企微 + 二维码回显
   ================================================================ */
var trrecPage = 1, trrecTotalPages = 1;
var poolData = null;                 // 待分配池缓存（分配向导预填用）
var trMode = "resigned";             // resigned / active / group
var trEditId = null;                 // 活码编辑目标（null=新建）
var cwayMembers = [];                // 成员下拉缓存

function trStatusTag(s){
  if(s === "done") return '<span class="tag success">成功</span>';
  if(s === "failed") return '<span class="tag danger">失败</span>';
  return '<span class="tag">受理中</span>';
}

/* ---------- 待分配池 ---------- */
/* ---------- 离职继承监控总览（V1.2 FR-OFF-001：/transfers/pending/summary） ---------- */
async function loadTransferSummary(){
  $("tb-trsum-gap").innerHTML = '<tr><td colspan="6"><div class="empty">加载中…</div></td></tr>';
  try{
    var d = await api("GET", TRANSFER_API + "/pending/summary");
    $("trsum-resigned").textContent = fmtNum(d.resigned_member_cnt);
    $("trsum-cust").textContent = fmtNum(d.pending_customer_cnt);
    $("trsum-group").textContent = fmtNum(d.pending_group_cnt);
    $("trsum-dc").textContent = fmtNum(d.done_customer_30d);
    $("trsum-dg").textContent = fmtNum(d.done_group_30d);
    $("trsum-total").textContent = fmtNum(d.pending_total);
    var rows = (d.gaps || []).map(function(g, i){
      return "<tr>"
        + "<td class='num'>" + (i + 1) + "</td>"
        + "<td>" + esc(g.from_name || g.from_userid) + "</td>"
        + "<td><code>" + esc(g.from_userid) + "</code></td>"
        + "<td class='num'>" + fmtNum(g.customer_count) + "</td>"
        + "<td class='num'>" + fmtNum(g.group_count) + "</td>"
        + "<td class='num'>" + fmtNum(g.pending_total) + "</td>"
        + "</tr>";
    }).join("");
    $("tb-trsum-gap").innerHTML = rows || '<tr><td colspan="6"><div class="empty">暂无交接缺口</div></td></tr>';
  }catch(e){
    $("tb-trsum-gap").innerHTML = '<tr><td colspan="6"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}
$("btn-trsum-refresh").onclick = function(){ loadTransferSummary(); };

async function loadTransferPool(){
  try{
    poolData = await api("GET", TRANSFER_API + "/pending");
    renderResigned(); renderPoolCustomers(); renderPoolGroups();
  }catch(e){
    $("tb-resigned").innerHTML = '<tr><td colspan="5"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

function renderResigned(){
  var tb = $("tb-resigned"), items = (poolData && poolData.resigned_members) || [];
  if(!items.length){
    tb.innerHTML = '<tr><td colspan="5"><div class="empty">暂无离职成员待分配（通讯录同步后自动发现）</div></td></tr>';
    return;
  }
  tb.innerHTML = items.map(function(m){
    return '<tr><td><b>' + esc(m.from_name) + '</b></td><td>' + esc(m.from_userid) + '</td>'
      + '<td>' + m.customer_count + '</td><td>' + m.group_count + '</td>'
      + '<td><button class="btn sm" onclick="openTransferWizard(\'resigned\', \'' + esc(m.from_userid) + '\')">分配客户</button> '
      + '<button class="btn sm" onclick="openTransferWizard(\'group\', \'' + esc(m.from_userid) + '\')">转移群</button></td></tr>';
  }).join("");
}

function renderPoolCustomers(){
  var tb = $("tb-pool-cust"), items = (poolData && poolData.customers) || [];
  if(!items.length){
    tb.innerHTML = '<tr><td colspan="4"><div class="empty">待分配池为空</div></td></tr>';
    return;
  }
  tb.innerHTML = items.map(function(c){
    return '<tr><td>' + esc(c.customer_name || "（未同步姓名）") + '</td><td>' + esc(maskEuid(c.external_userid)) + '</td>'
      + '<td>' + esc(c.from_name) + '</td>'
      + '<td><button class="btn sm" onclick="openTransferWizard(\'resigned\', \'' + esc(c.from_userid) + '\', \'' + esc(c.external_userid) + '\')">分配</button></td></tr>';
  }).join("");
}

function renderPoolGroups(){
  var tb = $("tb-pool-group"), items = (poolData && poolData.groups) || [];
  if(!items.length){
    tb.innerHTML = '<tr><td colspan="5"><div class="empty">待转移群为空</div></td></tr>';
    return;
  }
  tb.innerHTML = items.map(function(g){
    return '<tr><td>' + esc(g.group_name || "（未命名群）") + '</td><td>' + esc(maskEuid(g.chat_id)) + '</td>'
      + '<td>' + (g.member_count || 0) + '</td><td>' + esc(g.from_name) + '</td>'
      + '<td><button class="btn sm" onclick="openTransferWizard(\'group\', \'' + esc(g.from_userid) + '\', \'' + esc(g.chat_id) + '\')">转移</button></td></tr>';
  }).join("");
}

/* ---------- 分配向导 ---------- */
async function loadMemberOptions(status, selected){
  var data = await api("GET", SYNC_API + "/members?page=1&page_size=200&status=" + status);
  return (data.items || []).map(function(m){
    return { userid: m.wecom_userid, name: m.name || m.wecom_userid,
             sel: selected === m.wecom_userid };
  });
}

function fillSelect(el, opts, emptyText){
  el.innerHTML = "";
  if(!opts.length){
    el.innerHTML = '<option value="">' + esc(emptyText) + '</option>';
    return;
  }
  opts.forEach(function(o){
    var op = document.createElement("option");
    op.value = o.userid; op.textContent = o.name + "（" + o.userid + "）";
    if(o.sel) op.selected = true;
    el.appendChild(op);
  });
}

async function openTransferWizard(mode, prefillFrom, prefillObj){
  trMode = mode;
  $("tr-result").style.display = "none";
  $("tr-body").style.display = "";
  $("btn-transfer-submit").style.display = "";
  openModal("m-transfer");
  // Tab 状态
  Array.prototype.forEach.call(document.querySelectorAll(".tr-tab"), function(t){
    t.classList.toggle("on", t.dataset.trtab === mode);
  });
  var isGroup = mode === "group";
  $("tr-from-label").textContent = isGroup ? "原群主" : (mode === "resigned" ? "移交方（离职成员）" : "移交方（在职成员）");
  $("tr-to-label").textContent = isGroup ? "新群主" : "接替成员";
  $("tr-objs-label").textContent = isGroup ? "客户群列表" : "客户列表";
  $("tr-objs").placeholder = isGroup ? "每行一个 chat_id" : "每行一个 external_userid";
  $("tr-msg-row").style.display = isGroup ? "none" : "";
  $("tr-objs-tip").textContent = isGroup
    ? "每行一个客户群 chat_id；可从待分配池点击「转移」自动带入。"
    : "每行一个客户 external_userid；可从待分配池点击「分配」自动带入。";
  $("tr-modal-title").textContent = mode === "resigned" ? "离职分配向导"
    : (mode === "active" ? "在职转接向导" : "客户群转移向导");
  $("tr-objs").value = prefillObj ? prefillObj + "\n" : "";
  $("tr-msg").value = "";
  // 下拉加载：from（离职=0 / 在职或群=1 且放开全部在职），to 恒为在职
  var fromStatus = mode === "resigned" ? 0 : 1;
  var fromOpts = [], toOpts = [];
  try{
    fromOpts = await loadMemberOptions(fromStatus, prefillFrom || "");
    toOpts = await loadMemberOptions(1, "");
  }catch(e){
    fillSelect($("tr-from"), [], "成员加载失败"); fillSelect($("tr-to"), [], "成员加载失败");
    showMsg("成员列表加载失败：" + e.message, "error");
    return;
  }
  fillSelect($("tr-from"), fromOpts, fromStatus === 0 ? "无离职成员" : "无在职成员");
  if(prefillFrom && fromOpts.every(function(o){ return o.userid !== prefillFrom; })){
    // 预填成员不在下拉（如已被逻辑删）→ 手动插入首项保证不丢
    var op = document.createElement("option");
    op.value = prefillFrom; op.textContent = prefillFrom + "（预填）"; op.selected = true;
    $("tr-from").insertBefore(op, $("tr-from").firstChild);
  }
  fillSelect($("tr-to"), toOpts, "无在职成员可接替");
}

Array.prototype.forEach.call(document.querySelectorAll(".tr-tab"), function(t){
  t.onclick = function(){ openTransferWizard(t.dataset.trtab, "", ""); };
});

$("btn-transfer-new").onclick = function(){ openTransferWizard("resigned", "", ""); };
$("btn-pool-refresh").onclick = function(){ loadTransferPool(); };

$("btn-transfer-submit").onclick = async function(){
  var from = $("tr-from").value, to = $("tr-to").value;
  var objs = $("tr-objs").value.split("\n").map(function(s){ return s.trim(); }).filter(Boolean);
  if(!from){ showMsg("请选择移交方", "error"); return; }
  if(!to){ showMsg("请选择接替成员/新群主", "error"); return; }
  if(!objs.length){ showMsg("请填写至少一个" + (trMode === "group" ? " chat_id" : " external_userid"), "error"); return; }
  var btn = $("btn-transfer-submit");
  btn.disabled = true;
  try{
    var data;
    if(trMode === "group"){
      data = await api("POST", TRANSFER_API + "/group", { from_userid: from, new_owner: to, chat_ids: objs });
      renderGroupResults(data);
    }else{
      var body = { from_userid: from, to_userid: to, external_userids: objs };
      if($("tr-msg").value.trim()) body.transfer_success_msg = $("tr-msg").value.trim();
      var url = TRANSFER_API + (trMode === "resigned" ? "/customer" : "/customer-active");
      data = await api("POST", url, body);   // 部分成功 200；全失败 api 抛错含逐项结果
      renderCustomerResults(data);
    }
    $("tr-body").style.display = "none";
    $("tr-result").style.display = "";
    $("btn-transfer-submit").style.display = "none";
    loadTransferPool(); loadTransferRecords();
  }catch(e){
    // 全部失败（502）也带逐项结果 → 解析回显
    if(e.data && e.data.results){
      if(trMode === "group") renderGroupResults(e.data);
      else renderCustomerResults(e.data);
      $("tr-body").style.display = "none";
      $("tr-result").style.display = "";
      $("btn-transfer-submit").style.display = "none";
      loadTransferPool(); loadTransferRecords();
    }else{
      showMsg("转移失败：" + e.message, "error");
    }
  }finally{
    btn.disabled = false;
  }
};

function renderCustomerResults(data){
  var ACTION_LABEL = { rewritten: "已改写跟进行", released: "已解除原跟进", "released+reactivated": "解除+恢复接替人行" };
  $("tr-rt-obj-h").textContent = "客户";
  $("tr-result-sum").innerHTML = "移交方 <b>" + esc(data.from_userid) + "</b> → 接替 <b>" + esc(data.to_userid) + "</b>：成功 "
    + data.success_count + "，失败 " + data.failed_count + "。" + esc(data.message || "");
  $("tr-result-body").innerHTML = (data.results || []).map(function(r){
    return '<tr><td>' + esc(maskEuid(r.external_userid)) + '</td>'
      + '<td>' + trStatusTag(r.status === "success" ? "done" : "failed") + '</td>'
      + '<td>' + (r.errcode == null ? "—" : r.errcode) + '</td>'
      + '<td>' + esc(r.errmsg || "") + (r.local_action ? "｜" + (ACTION_LABEL[r.local_action] || r.local_action) : "") + '</td></tr>';
  }).join("") || '<tr><td colspan="4"><div class="empty">无结果</div></td></tr>';
}

function renderGroupResults(data){
  $("tr-rt-obj-h").textContent = "客户群";
  $("tr-result-sum").innerHTML = "原群主 <b>" + esc(data.from_userid) + "</b> → 新群主 <b>" + esc(data.new_owner) + "</b>：成功 "
    + data.success_count + "，失败 " + data.failed_count + "。" + esc(data.message || "");
  $("tr-result-body").innerHTML = (data.results || []).map(function(r){
    return '<tr><td>' + esc(maskEuid(r.chat_id)) + '</td>'
      + '<td>' + trStatusTag(r.status === "success" ? "done" : "failed") + '</td>'
      + '<td>—</td><td>' + esc(r.errmsg || "") + '</td></tr>';
  }).join("") || '<tr><td colspan="4"><div class="empty">无结果</div></td></tr>';
}

/* ---------- 转移记录 ---------- */
async function loadTransferRecords(){
  var url = TRANSFER_API + "/records?page=" + trrecPage + "&page_size=10";
  if($("trrec-type").value) url += "&transfer_type=" + $("trrec-type").value;
  if($("trrec-status").value) url += "&status=" + $("trrec-status").value;
  if($("trrec-from").value.trim()) url += "&from_userid=" + encodeURIComponent($("trrec-from").value.trim());
  try{
    var data = await api("GET", url);
    var items = data.items || [];
    trrecTotalPages = Math.max(1, Math.ceil((data.total || 0) / 10));
    $("trrec-total").textContent = "共 " + (data.total || 0) + " 条";
    $("trrec-cur").textContent = trrecPage + " / " + trrecTotalPages;
    var tb = $("tb-trrec");
    if(!items.length){ tb.innerHTML = '<tr><td colspan="8"><div class="empty">暂无转移记录</div></td></tr>'; return; }
    tb.innerHTML = items.map(function(r){
      var obj = r.transfer_type === "group" ? esc(maskEuid(r.chat_id)) : esc(maskEuid(r.external_userid));
      return '<tr><td>' + (r.transfer_type === "group" ? "群转移" : "客户继承") + '</td>'
        + '<td>' + obj + '</td><td>' + esc(r.from_userid) + '</td><td>' + esc(r.to_userid) + '</td>'
        + '<td>' + trStatusTag(r.status) + '</td>'
        + '<td>' + (r.err_code == null ? "—" : r.err_code) + '</td>'
        + '<td>' + esc(r.err_msg || "—") + '</td>'
        + '<td>' + fmtTime(r.sync_time || r.create_time) + '</td></tr>';
    }).join("");
  }catch(e){
    $("tb-trrec").innerHTML = '<tr><td colspan="8"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

$("btn-trrec-search").onclick = function(){ trrecPage = 1; loadTransferRecords(); };
$("btn-trrec-reset").onclick = function(){
  $("trrec-type").value = ""; $("trrec-status").value = ""; $("trrec-from").value = "";
  trrecPage = 1; loadTransferRecords(); showMsg("筛选条件已重置");
};
$("btn-trrec-refresh").onclick = function(){ loadTransferRecords(); };
$("trrec-prev").onclick = function(){ if(trrecPage > 1){ trrecPage--; loadTransferRecords(); } };
$("trrec-next").onclick = function(){ if(trrecPage < trrecTotalPages){ trrecPage++; loadTransferRecords(); } };

/* ---------- 获客活码 ---------- */
async function loadContactWays(){
  try{
    var data = await api("GET", CONTACT_WAY_API);
    renderContactWays(data.items || []);
  }catch(e){
    $("tb-cway").innerHTML = '<tr><td colspan="8"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

function renderContactWays(items){
  var tb = $("tb-cway");
  if(!items.length){ tb.innerHTML = '<tr><td colspan="8"><div class="empty">暂无活码，点击右上角「新建活码」创建</div></td></tr>'; return; }
  tb.innerHTML = items.map(function(w){
    var typeLabel = (w.way_type === 2 ? "多人" : "单人") + "/" + (w.scene === 2 ? "群聊" : "单聊");
    var qr = w.qr_code_url && w.status === 1
      ? '<img class="qr-img" src="' + esc(w.qr_code_url) + '" alt="二维码" onclick="window.open(\'' + esc(w.qr_code_url) + '\')">'
      : '<span class="tip">—</span>';
    var autoTags = (w.auto_tag_ids || []).length ? (w.auto_tag_ids.length + " 个") : "—";
    var ops = w.status === 1
      ? '<button class="btn sm" onclick="openCwayModal(' + w.id + ')">编辑</button> '
        + '<button class="btn sm" onclick="deleteContactWay(' + w.id + ', \'' + esc(w.way_name) + '\')">删除</button>'
      : '<span class="tip">已删除</span>';
    return '<tr><td>' + qr + '</td><td><b>' + esc(w.way_name) + '</b></td><td>' + typeLabel + '</td>'
      + '<td>' + esc((w.user || []).join("、") || "—") + '</td>'
      + '<td>' + esc(w.state || "—") + '</td><td>' + autoTags + '</td>'
      + '<td>' + (w.status === 1 ? '<span class="tag success">有效</span>' : '<span class="tag">已删除</span>') + '</td>'
      + '<td>' + ops + '</td></tr>';
  }).join("");
}

async function openCwayModal(wayId){
  trEditId = wayId || null;
  $("cway-modal-title").textContent = wayId ? "编辑渠道活码" : "新建渠道活码";
  $("cw-name").value = ""; $("cw-users").value = ""; $("cw-state").value = ""; $("cw-tags").value = "";
  $("cw-type").value = "1"; $("cw-scene").value = "1"; $("cw-skipverify").classList.add("on");
  if(wayId){
    try{
      var data = await api("GET", CONTACT_WAY_API + "/" + wayId);
      $("cw-name").value = data.way_name || "";
      $("cw-type").value = String(data.way_type || 1);
      $("cw-scene").value = String(data.scene || 1);
      $("cw-users").value = (data.user || []).join("\n");
      $("cw-state").value = data.state || "";
      $("cw-tags").value = (data.auto_tag_ids || []).join("\n");
      $("cw-skipverify").classList.toggle("on", data.skip_verify === 1);
    }catch(e){
      showMsg("活码详情加载失败：" + e.message, "error");
      return;
    }
  }
  openModal("m-cway");
}

$("btn-cway-new").onclick = function(){ openCwayModal(null); };
$("cw-skipverify").onclick = function(){ this.classList.toggle("on"); };

$("btn-cway-save").onclick = async function(){
  var name = $("cw-name").value.trim();
  var users = $("cw-users").value.split("\n").map(function(s){ return s.trim(); }).filter(Boolean);
  var tags = $("cw-tags").value.split("\n").map(function(s){ return s.trim(); }).filter(Boolean);
  if(!name){ showMsg("请填写活码名称", "error"); return; }
  if(!users.length){ showMsg("请填写至少一个使用成员 userid", "error"); return; }
  var body = {
    way_name: name,
    way_type: parseInt($("cw-type").value, 10),
    scene: parseInt($("cw-scene").value, 10),
    user: users,
    skip_verify: $("cw-skipverify").classList.contains("on"),
    state: $("cw-state").value.trim() || null,
    auto_tag_ids: tags.length ? tags : null
  };
  var btn = $("btn-cway-save");
  btn.disabled = true;
  try{
    if(trEditId){
      await api("PUT", CONTACT_WAY_API + "/" + trEditId, body);
      showMsg("活码已更新（写回企微）");
    }else{
      var r = await api("POST", CONTACT_WAY_API, body);
      showMsg(r.message || "活码创建成功（二维码已回显）");
    }
    closeModal("m-cway");
    loadContactWays();
  }catch(e){
    showMsg("保存失败：" + e.message, "error");
  }finally{
    btn.disabled = false;
  }
};

async function deleteContactWay(wayId, name){
  if(!confirm("确认删除活码「" + name + "」？删除后企微侧二维码即刻失效。")) return;
  try{
    await api("DELETE", CONTACT_WAY_API + "/" + wayId);
    showMsg("活码已删除（写回企微）");
    loadContactWays();
  }catch(e){
    showMsg("删除失败：" + e.message, "error");
  }
}


/* ================================================================
   初始化（W2：登录态引导 → 权限过滤菜单 → 打开默认页）
   ================================================================ */
async function boot(){
  if(!TOKEN){ gotoLogin(); return; }
  // 会话校验（/me）：401/异常 → 登录页
  try{
    var r = await fetch(AUTH_API + "/me", { headers: { "Authorization": "Bearer " + TOKEN } });
    if(r.status === 401){ gotoLogin(); return; }
    if(!r.ok) throw new Error("HTTP " + r.status);
    ME = await r.json();
  }catch(e){
    if(TOKEN) showMsg("登录态校验失败：" + e.message, "error");
    setTimeout(gotoLogin, 600);
    return;
  }
  // 顶栏用户区
  var u = ME.user || {};
  $("tb-username").textContent = u.username || "-";
  $("tb-role").textContent = u.role_name || (u.role || "-");
  $("tb-avatar").textContent = (u.username || "U").charAt(0).toUpperCase();

  // 菜单按权限点过滤
  filterModulesByPerms();
  if(!hasAnyModule()){
    showMsg("当前账号无任何菜单权限，请联系管理员", "error");
    return;
  }
  renderSidenav();   // D1 方案二：按权限渲染手风琴侧栏（登录后首次）
  /* 动态门店菜单：有统计权限才注入（每家门店一个子菜单）。
     异步加载失败不影响主流程，仅该组菜单缺门店项 */
  if(ME.perms && ME.perms.indexOf("wecom:stat:read") >= 0){
    /* for_menu=1：菜单口径（权限按统计域；非 ALL 档不要求该店有可见群） */
    api("GET", GROUP_API + "/store-options?for_menu=1").then(function(data){
      registerStorePages(data.items || []);
      /* 当前若停在数据统计模块（或某门店页），刷新左侧子菜单显示门店项 */
      var inStat = String(activePage).indexOf("store-") === 0;
      if(!inStat){
        Object.keys(MODULES).forEach(function(k){
          MODULES[k].subs.forEach(function(s){ if(s.page === activePage && k === "stat") inStat = true; });
        });
      }
      renderSidenav();                       // 门店项注入后重建手风琴侧栏
      if(inStat) setSidenavActive("stat", activePage);
    }).catch(function(e){ /* 门店菜单加载失败静默（看板/预警不受影响） */ });
  }
  // 默认落地：有统计权限则进「工作台首页」，否则打开第一个有权限的页面；
  // D2：若本会话有已保存页签（scrm.tabs）则恢复上次停留页（逐签经权限校验，失效签自动剔除）
  var firstMod = Object.keys(MODULES).find(function(k){ return MODULES[k].subs.length > 0; });
  var defaultPage = (ME.perms && ME.perms.indexOf("wecom:stat:read") >= 0)
    ? "dashboard" : MODULES[firstMod].subs[0].page;
  var restoredActive = loadTabs();
  openTab(restoredActive || defaultPage);
}

/* ---------- 退出登录 ---------- */
$("btn-logout").onclick = async function(){
  try{
    await api("POST", AUTH_API + "/logout", {});
    showMsg("已退出登录");
  }catch(e){ /* 会话已失效也直接回登录页 */ }
  try{ sessionStorage.removeItem(TABS_KEY); }catch(e2){}   /* D2：清页签会话，防换账号恢复旧页签 */
  openTabs = []; activePage = "dept";
  gotoLogin();
};

boot();

/* ================================================================
   页面五：数据库连接配置（W10，仅 system:dbconfig:* 可见，admin）
   ================================================================ */
var DBCONFIG_API = "/api/v1/system/db-config";
var dbcfgEditId = null;   // null=新增模式
var DB_SOURCE_LABEL = { env: "环境变量 DATABASE_URL（引导连接）", table: "库内启用配置（system_db_config）" };

async function loadDbConfigs(){
  try{
    var data = await api("GET", DBCONFIG_API + "/");
    window.__dbcfgRows = data.items;
    var srcLabel = DB_SOURCE_LABEL[data.active_source] || data.active_source;
    var srcText = "当前生效来源：" + srcLabel;
    if(data.active_source === "table" && data.active_config_id) srcText += "（配置 #" + data.active_config_id + "）";
    srcText += "。启用新配置后需重启服务生效。";
    $("dbcfg-source-text").textContent = srcText;
    var canWrite = ME && ME.perms && ME.perms.indexOf("system:dbconfig:write") >= 0;
    var tb = $("tb-dbcfg");
    if(!data.items.length){
      tb.innerHTML = '<tr><td colspan="11"><div class="empty">暂无配置（当前使用 DATABASE_URL 引导连接）</div></td></tr>';
      return;
    }
    tb.innerHTML = data.items.map(function(c){
      var statusBadge = c.status === 1
        ? '<span class="tag" style="color:var(--success)">启用中</span>'
        : '<span class="tag">备用</span>';
      var testInfo = c.last_test_time
        ? (c.last_test_ok === 1 ? "✅ " : "❌ ") + esc(c.last_test_msg || "") + "<br><small>" + esc(c.last_test_time) + "</small>"
        : "未测试";
      var hostPort = esc(c.host || "") + ":" + (c.port || "");
      var ops = canWrite
        ? '<button class="btn btn-sm" onclick="openDbCfgEdit(' + c.id + ')">编辑</button> '
          + '<button class="btn btn-sm" onclick="testDbCfg(' + c.id + ', this)">测连</button> '
          + (c.status === 1
              ? '<button class="btn btn-sm" onclick="disableDbCfg(' + c.id + ')">停用</button>'
              : '<button class="btn btn-sm btn-primary" onclick="activateDbCfg(' + c.id + ', this)">启用</button>')
        : '<span class="tip">只读</span>';
      return "<tr><td>" + c.id + "</td><td>" + esc(c.config_name) + "</td><td>" + esc(c.db_type) + "</td>"
        + "<td>" + hostPort + "</td><td>" + esc(c.database_name) + "</td>"
        + "<td>" + esc(c.username || "—") + "</td><td>" + esc(c.password_masked || "—") + "</td>"
        + "<td>" + c.pool_size + "</td><td>" + statusBadge + "</td><td>" + testInfo + "</td><td>" + ops + "</td></tr>";
    }).join("");
  }catch(e){
    $("tb-dbcfg").innerHTML = '<tr><td colspan="11"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

function openDbCfgCreate(){
  dbcfgEditId = null;
  $("dbcfg-modal-title").textContent = "新增数据库配置";
  $("db-name").value = ""; $("db-type").value = "mysql";
  $("db-host").value = "127.0.0.1"; $("db-port").value = 3306;
  $("db-database").value = ""; $("db-username").value = ""; $("db-password").value = "";
  $("db-pool").value = 10; $("db-remark").value = "";
  $("dbcfg-modal-alert").className = "alert";
  toggleDbTypeRows();
  openModal("m-dbcfg");
}

function openDbCfgEdit(id){
  var c = (window.__dbcfgRows || []).find(function(r){ return r.id === id; });
  if(!c) return;
  dbcfgEditId = id;
  $("dbcfg-modal-title").textContent = "编辑数据库配置 #" + id;
  $("db-name").value = c.config_name; $("db-type").value = c.db_type;
  $("db-host").value = c.host || ""; $("db-port").value = c.port || 3306;
  $("db-database").value = c.database_name; $("db-username").value = c.username || "";
  $("db-password").value = ""; $("db-pool").value = c.pool_size; $("db-remark").value = c.remark || "";
  $("dbcfg-modal-alert").className = "alert";
  toggleDbTypeRows();
  openModal("m-dbcfg");
}

function toggleDbTypeRows(){
  var isMysql = $("db-type").value === "mysql";
  ["row-db-host", "row-db-port", "row-db-username", "row-db-password"].forEach(function(rid){
    $(rid).style.display = isMysql ? "" : "none";
  });
}

$("db-type").onchange = toggleDbTypeRows;
$("btn-dbcfg-create").onclick = openDbCfgCreate;

$("btn-dbcfg-save").onclick = async function(){
  var btn = this;
  var body = {
    id: dbcfgEditId,
    config_name: $("db-name").value.trim(),
    db_type: $("db-type").value,
    host: $("db-host").value.trim() || null,
    port: parseInt($("db-port").value, 10) || 3306,
    database_name: $("db-database").value.trim(),
    username: $("db-username").value.trim() || null,
    password: $("db-password").value || null,
    pool_size: parseInt($("db-pool").value, 10) || 10,
    remark: $("db-remark").value.trim() || null
  };
  if(!body.config_name || !body.database_name){ showMsg("配置名称与库名必填", "error"); return; }
  btnLoading(btn, true, "保存并测连中…");
  try{
    var saved = await api("POST", DBCONFIG_API + "/", body);
    var alertBox = $("dbcfg-modal-alert");
    if(saved.last_test_ok === 1){
      closeModal("m-dbcfg");
      showMsg("保存成功，连接测试通过");
    }else{
      alertBox.className = "alert error show";
      alertBox.textContent = "配置已保存，但连接测试失败：" + (saved.last_test_msg || "") + "。请检查参数后重新保存。";
    }
    loadDbConfigs();
  }catch(e){
    showMsg("保存失败：" + e.message, "error");
  }finally{
    btnLoading(btn, false, "保存并测连中…");
  }
};

async function testDbCfg(id, btn){
  btnLoading(btn, true, "测试中…");
  try{
    var r = await api("POST", DBCONFIG_API + "/" + id + "/test-connection", {});
    if(r.success){
      showMsg("连接成功（" + r.elapsed_ms + "ms" + (r.server_version ? "，版本 " + r.server_version : "") + "）");
    }else{
      showMsg("连接失败：" + r.message, "error");
    }
    loadDbConfigs();
  }catch(e){
    showMsg("测试失败：" + e.message, "error");
  }finally{
    btnLoading(btn, false, "测试中…");
  }
}

async function activateDbCfg(id, btn){
  if(!confirm("启用该配置？原启用项将自动停用；重启服务后生效，当前进程连接不变。")) return;
  btnLoading(btn, true, "启用中…");
  try{
    var r = await api("POST", DBCONFIG_API + "/" + id + "/activate", {});
    showMsg(r.message || "已启用，重启后生效");
    loadDbConfigs();
  }catch(e){
    showMsg("启用失败：" + e.message, "error");
    loadDbConfigs();
  }finally{
    btnLoading(btn, false, "启用中…");
  }
}

async function disableDbCfg(id){
  if(!confirm("停用该配置？重启后将沿用 DATABASE_URL 引导连接。")) return;
  try{
    var r = await api("POST", DBCONFIG_API + "/" + id + "/disable", {});
    showMsg(r.message || "已停用");
    loadDbConfigs();
  }catch(e){
    showMsg("停用失败：" + e.message, "error");
  }
}

/* ================================================================
   客户初始化卡片（W10 T2：分片断点续跑 + 进度条 + resume）
   ================================================================ */
var INIT_API = SYNC_API + "/customer-init";
var initPollTimer = null;
var currentInitTaskId = null;   // 最近一条初始化主任务 id（进度/分片/resume 用）

$("btn-cust-init").onclick = async function(){
  if(!confirm("启动客户初始化？将按白名单成员 ≤100/片 全量拉取客户与跟进关系（存量库建议走初始化）。")) return;
  btnLoading(this, true, "启动中…");
  try{
    var r = await api("POST", INIT_API, {});
    showMsg(r.message || "客户初始化已启动");
    currentInitTaskId = r.init_task_id;
    prependOptimisticRow(r.task_id, "customer_init");  // P1 乐观 UI（总账行）
    loadInitProgress();
  }catch(e){
    showMsg("启动失败：" + e.message, "error");
  }finally{
    btnLoading(this, false, "启动中…");
  }
};

$("btn-cust-resume").onclick = async function(){
  if(currentInitTaskId == null) return;
  if(!confirm("续跑初始化任务？只重跑非 done 分片（失败分片自动重试）。")) return;
  btnLoading(this, true, "续跑中…");
  try{
    var r = await api("POST", INIT_API + "/" + currentInitTaskId + "/resume", {});
    showMsg(r.message || "已续跑");
    loadInitProgress();
  }catch(e){
    showMsg("续跑失败：" + e.message, "error");
  }finally{
    btnLoading(this, false, "续跑中…");
  }
};

async function loadInitProgress(){
  try{
    // 定位最近一条初始化主任务（latest 轻端点：init_task_id ≠ 总账 id，不可混用）
    if(currentInitTaskId == null){
      var latest = await api("GET", INIT_API + "/latest");
      currentInitTaskId = latest.init_task_id;
    }
    var p = await api("GET", INIT_API + "/" + currentInitTaskId);
    $("init-progress").style.display = "";
    $("init-bar").style.width = p.progress + "%";
    $("init-bar").style.background = p.failed_shards > 0 ? "var(--warning)" : "";
    $("init-pct").textContent = p.progress + "%";
    $("init-eta").textContent = p.eta_seconds != null
      ? "剩余约 " + Math.ceil(p.eta_seconds / 60) + " 分钟" : "";
    $("btn-cust-resume").style.display =
      (p.status === "failed" || p.status === "paused") && p.failed_shards > 0 ? "" : "none";
    var stat = "分片 <b>" + p.finished_shards + "/" + p.total_shards + "</b>"
      + "（done " + p.done_shards + " / running " + p.running_shards + " / pending " + p.pending_shards
      + (p.failed_shards ? " / <span class='bad'>failed " + p.failed_shards + "</span>" : "") + "）"
      + "　成员 <b>" + p.total_members + "</b>"
      + "　客户新增/更新/跳过 <b>" + p.customer_inserted + "/" + p.customer_updated + "/" + p.customer_skipped + "</b>"
      + "　关系新增/更新 <b>" + p.follow_inserted + "/" + p.follow_updated + "</b>"
      + (p.remark ? "　" + esc(p.remark) : "");
    $("init-stats").innerHTML = stat;
    // 分片明细：P1 优化后默认用进度接口内联的 shards 第一页，不再发第二次请求。
    // 仅失败排障场景（status=failed 且有失败分片）才单独发 status=failed 筛选。
    var shards;
    if(p.failed_shards > 0 && p.status === "failed"){
      shards = await api("GET", INIT_API + "/" + currentInitTaskId + "/shards?page=1&page_size=20&status=failed");
    }else if(p.shards){
      shards = p.shards;  // 内联数据
    }else{
      shards = { items: [] };
    }
    $("tb-initshards").innerHTML = shards.items.map(function(s){
      var st = s.status === "done" ? "<span style='color:var(--success)'>done</span>"
        : s.status === "failed" ? "<span style='color:var(--danger)'>failed</span>"
        : s.status === "running" ? "<span style='color:var(--primary)'>running</span>" : "pending";
      return "<tr><td>#" + s.shard_index + "</td><td>" + s.member_count + "</td><td>" + st + "</td>"
        + "<td>" + s.attempt + "</td><td>" + esc(s.error_msg || "") + "</td>"
        + "<td>" + fmtTime(s.started_time) + "</td><td>" + fmtTime(s.finished_time) + "</td></tr>";
    }).join("") || '<tr><td colspan="7"><div class="empty">分片创建中…</div></td></tr>';
    // 3s 轮询（运行中才轮询，§六.5）
    scheduleInitPoll(p.status === "running");
  }catch(e){
    // 主任务尚未创建（还没触发过初始化）→ 隐藏卡片
    $("init-progress").style.display = "none";
  }
}

function scheduleInitPoll(hasRunning){
  if(initPollTimer){ clearInterval(initPollTimer); initPollTimer = null; }
  if(hasRunning){
    initPollTimer = setInterval(function(){
      // 性能优化（P0）：Tab 后台不轮询，切回时由 visibilitychange 立即拉一次
      if(document.visibilityState !== "visible") return;
      if(document.querySelector("#page-sync.active")) loadInitProgress();
    }, 3000);
  }
}

/* ================================================================
   客户增量同步卡片（W10 T3：list 轻量 diff + 定时调度 + 上轮结果）
   ================================================================ */
var DELTA_API = SYNC_API + "/customer-delta";

$("btn-cust-delta").onclick = async function(){
  if(!confirm("立即执行客户增量同步？list 轻量对比只处理差异（新增对落库/解除对软删/无变化零写库）；与客户初始化互斥。")) return;
  btnLoading(this, true, "同步中…");
  try{
    var r = await api("POST", DELTA_API, {});
    showMsg(r.message || "增量同步已启动");
    prependOptimisticRow(r.task_id, "customer_delta");  // P1 乐观 UI
    loadSyncTasks();
    loadDeltaLatest();
  }catch(e){
    showMsg("增量同步失败：" + e.message, "error");
  }finally{
    btnLoading(this, false, "同步中…");
  }
};

async function loadDeltaLatest(){
  try{
    var r = await api("GET", DELTA_API + "/latest");
    var st = { success: "成功", partial: "部分完成", failed: "失败", running: "执行中" }[r.status] || r.status;
    $("delta-info").innerHTML = "上轮增量：<b>#" + r.task_id + "</b> " + esc(st)
      + "（" + (TRIGGER_LABEL[r.trigger_type] || r.trigger_type)
      + " · 处理 " + r.success + "/" + r.total + "，失败 " + r.fail + "） · "
      + fmtTime(r.start_time) + " → " + (r.end_time ? fmtTime(r.end_time) : "进行中")
      + (r.remark ? " · " + esc(r.remark) : "");
  }catch(e){
    $("delta-info").textContent = "尚未执行过增量同步";
  }
}

/* ================================================================
   客户变更事件页（W10 T4：落表/消费状态 + 重放，admin）
   ================================================================ */
var EVENTS_API = "/api/v1/wecom/wecom-events";
var evtPage = 1, evtTotalPages = 1;
var EVT_STATUS_TAG = {
  pending:   '<span class="tag primary">待消费</span>',
  processed: '<span class="tag success">已处理</span>',
  failed:    '<span class="tag danger">失败</span>',
  skipped:   '<span class="tag neutral">跳过</span>'
};
var EVT_TYPE_LABEL = {
  add_external_contact: "新增客户", add_half_external_contact: "新增客户(半)",
  edit_external_contact: "编辑客户", del_external_contact: "删除客户",
  del_follow_user: "删除跟进成员", transfer_success: "接替成功", transfer_fail: "接替失败"
};

async function loadEvents(p){
  if(p !== undefined) evtPage = p;
  try{
    var status = $("evt-status").value;
    var type = $("evt-type").value;
    var data = await api("GET", EVENTS_API + "/?page=" + evtPage + "&page_size=20"
      + (status ? "&status=" + status : "") + (type ? "&event_type=" + type : ""));
    evtTotalPages = Math.max(1, Math.ceil(data.total / 20));
    if(evtPage > evtTotalPages) evtPage = evtTotalPages;
    $("evt-pg-total").textContent = "共 " + data.total + " 条";
    $("evt-pg-cur").textContent = evtPage + " / " + evtTotalPages;
    $("evt-prev").disabled = evtPage <= 1;
    $("evt-next").disabled = evtPage >= evtTotalPages;
    var canReplay = ME && ME.perms && ME.perms.indexOf("system:dbconfig:write") >= 0;
    var tb = $("tb-events");
    if(!data.items.length){
      tb.innerHTML = '<tr><td colspan="10"><div class="empty">暂无事件（配置回调凭据后企微回调将自动落表）</div></td></tr>';
      return;
    }
    tb.innerHTML = data.items.map(function(e){
      var ops = "";
      if(canReplay && (e.status === "failed" || e.status === "skipped"))
        ops = '<button class="btn btn-sm" onclick="replayEvent(' + e.id + ')">重放</button>';
      var member = e.wecom_userid ? esc(maskEuid(e.wecom_userid)) : "—";
      var cust = e.external_userid ? esc(maskEuid(e.external_userid)) : "—";
      return "<tr>"
        + "<td>#" + e.id + "</td>"
        + "<td>" + (EVT_TYPE_LABEL[e.event_type] || esc(e.event_type)) + "</td>"
        + "<td><span class='cell-sub'>" + cust + "</span></td>"
        + "<td><span class='cell-sub'>" + member + "</span></td>"
        + "<td>" + (EVT_STATUS_TAG[e.status] || esc(e.status)) + "</td>"
        + "<td>" + e.retry_count + "</td>"
        + "<td>" + (e.error_msg ? "<span class='bad'>" + esc(e.error_msg) + "</span>" : "—") + "</td>"
        + "<td>" + fmtTime(e.process_time) + "</td>"
        + "<td>" + fmtTime(e.create_time) + "</td>"
        + "<td>" + (ops || "—") + "</td>"
        + "</tr>";
    }).join("");
  }catch(e){
    $("tb-events").innerHTML = '<tr><td colspan="10"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

async function replayEvent(id){
  if(!confirm("重放事件 #" + id + "？failed/skipped → pending，并自动触发事件消费任务（消费幂等）。")) return;
  try{
    var r = await api("POST", EVENTS_API + "/" + id + "/replay", {});
    showMsg(r.message || "已重放");
    loadEvents();
    loadSyncTasks();
  }catch(e){
    showMsg("重放失败：" + e.message, "error");
  }
}

/* ================================================================
   页面：系统管理 → 会话存档（配置 + 存档员工）
   【功能停用 2026-11-27】暂无会话存档需求：菜单项与路由钩子已注释、
   后端 main.py 路由/定时拉取/崩溃恢复已注释（模块代码全部保留）。
   恢复方式：取消 menu 注册、showPage 路由钩子、本区块事件绑定保持不动即可用。
   - 配置：GET/POST /api/v1/wecom/chatarchive/config（secret 脱敏回显）
   - 员工：/chatarchive/members 增删改查 + /sync/members 搜索圈选
   - 范围语义：启用名单非空 → 仅名单内员工参与的会话落库；空名单 → 全量
   ================================================================ */
var archCfgLoaded = false;
var archmPage = 1, archmTotalPages = 1;
var archpickPage = 1, archpickTotalPages = 1;
var archpickSel = {};   // userid -> {wecom_userid, name, department_names}

var ARCH_SCOPE_LABEL = { all: "全部会话", customer: "仅客户会话", internal: "仅内部会话" };

function archAlert(el, type, msg, keep){
  el.className = "alert " + type;
  el.style.display = "block";
  el.textContent = msg;
  if(!keep) setTimeout(function(){ el.style.display = "none"; }, 6000);
}

/* ---------- 存档配置：列表（多版本，启用行在前） ---------- */
async function loadArchiveConfig(){
  archCfgLoaded = true;
  var tb = $("tb-arch-cfg");
  try{
    var data = await api("GET", ARCHIVE_API + "/config");
    _archCfgCache = data.items || [];
    if(!_archCfgCache.length){
      tb.innerHTML = '<tr><td colspan="7"><div class="empty">尚未配置，请在下方保存存档 Secret</div></td></tr>';
      return;
    }
    var sorted = data.items.slice().sort(function(a, b){ return (b.status - a.status) || (b.publickey_ver - a.publickey_ver); });
    tb.innerHTML = sorted.map(function(c){
      var st = c.status === 1 ? '<span class="tag success">启用</span>' : '<span class="tag neutral">灰度保留</span>';
      var pub = c.rsa_public_key ? '<button class="tbtn" data-archpub="' + c.publickey_ver + '">查看公钥</button>' : "—";
      return "<tr>"
        + "<td>" + esc(c.config_name) + "</td>"
        + "<td>v" + c.publickey_ver + "</td>"
        + "<td>" + (c.archive_secret_masked ? "<code>" + esc(c.archive_secret_masked) + "</code>" : "—") + "</td>"
        + "<td>" + pub + "</td>"
        + "<td>" + st + "</td>"
        + "<td>" + fmtTime(c.update_time || c.create_time) + "</td>"
        + "<td></td>"
        + "</tr>";
    }).join("");
    Array.prototype.forEach.call(tb.querySelectorAll("[data-archpub]"), function(btn){
      btn.onclick = function(){ showArchivePublicKey(parseInt(btn.dataset.archpub, 10)); };
    });
  }catch(e){
    tb.innerHTML = '<tr><td colspan="7"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

var _archCfgCache = [];
function showArchivePublicKey(ver){
  var item = _archCfgCache.filter(function(c){ return c.publickey_ver === ver; })[0];
  if(!item) return;
  $("archpub-ver").textContent = "v" + ver;
  $("archpub-pem").value = item.rsa_public_key || "";
  openModal("m-archpub");
}

/* ---------- 保存配置 ---------- */
async function saveArchiveConfig(){
  var name = $("arch-name").value.trim();
  if(!name){ archAlert($("arch-save-result"), "error", "请填写配置名称"); return; }
  var secret = ($("arch-secret").value || "").trim();
  var firstTime = !$("arch-secret").placeholder || $("arch-secret").placeholder.indexOf("已配置") !== 0;
  if(!secret && firstTime){
    archAlert($("arch-save-result"), "error", "首次配置必须填写存档 Secret");
    return;
  }
  var priv = ($("arch-privkey").value || "").trim();
  var body = {
    config_name: name,
    archive_secret: secret || null,
    rsa_private_key: priv || null,
    remark: $("arch-remark").value.trim() || null
  };
  btnLoading($("btn-arch-save"), true, "保存中...");
  try{
    var item = await api("POST", ARCHIVE_API + "/config", body);
    archAlert($("arch-save-result"), "success", "配置已保存：公钥版本 v" + item.publickey_ver + "，请将 RSA 公钥上传至企微管理后台", true);
    $("arch-secret").value = ""; $("arch-privkey").value = "";
    $("arch-secret").placeholder = "已配置（" + (item.archive_secret_masked || "") + "），留空保留原值";
    loadArchiveConfig();
  }catch(e){
    archAlert($("arch-save-result"), "error", "保存失败：" + e.message);
  }finally{
    btnLoading($("btn-arch-save"), false, "保存配置");
  }
}

/* ---------- 存档员工：分页列表 ---------- */
async function loadArchiveMembers(p){
  if(p !== undefined) archmPage = p;
  var url = ARCHIVE_API + "/members?page=" + archmPage + "&page_size=10";
  var kw = $("arch-kw").value.trim();
  if(kw) url += "&keyword=" + encodeURIComponent(kw);
  var st = $("arch-status").value;
  if(st !== "") url += "&status=" + st;
  var tb = $("tb-arch-member");
  try{
    var data = await api("GET", url);
    archmTotalPages = Math.max(1, Math.ceil(data.total / 10));
    if(archmPage > archmTotalPages) archmPage = archmTotalPages;
    $("archm-total").textContent = "共 " + data.total + " 条";
    $("archm-cur").textContent = archmPage + " / " + archmTotalPages;
    $("archm-prev").disabled = archmPage <= 1;
    $("archm-next").disabled = archmPage >= archmTotalPages;
    if(!data.items.length){
      tb.innerHTML = '<tr><td colspan="7"><div class="empty">暂无存档员工，点击「添加员工」从通讯录圈选</div></td></tr>';
      return;
    }
    tb.innerHTML = data.items.map(function(m){
      var stTag = m.status === 1 ? '<span class="tag success">启用</span>' : '<span class="tag neutral">停用</span>';
      var ops = "<button class='tbtn' data-archtog='" + m.id + "|" + (m.status === 1 ? 0 : 1) + "|" + esc(m.wecom_userid) + "'>" + (m.status === 1 ? "停用" : "启用") + "</button>"
              + " <button class='tbtn danger' data-archdel='" + m.id + "|" + esc(m.wecom_userid) + "'>移除</button>";
      return "<tr>"
        + "<td>" + (m.name ? esc(m.name) : "—") + "</td>"
        + "<td>" + esc(m.wecom_userid) + "</td>"
        + "<td>" + (ARCH_SCOPE_LABEL[m.scope] || esc(m.scope)) + "</td>"
        + "<td>" + stTag + "</td>"
        + "<td>" + (m.remark ? esc(m.remark) : "—") + "</td>"
        + "<td>" + fmtTime(m.create_time) + "</td>"
        + "<td>" + ops + "</td>"
        + "</tr>";
    }).join("");
    Array.prototype.forEach.call(tb.querySelectorAll("[data-archtog]"), function(btn){
      btn.onclick = function(){
        var parts = btn.dataset.archtog.split("|");
        toggleArchiveMemberStatus([{ wecom_userid: parts[2], status: parseInt(parts[1], 10) }]);
      };
    });
    Array.prototype.forEach.call(tb.querySelectorAll("[data-archdel]"), function(btn){
      btn.onclick = function(){
        var parts = btn.dataset.archdel.split("|");
        delArchiveMember(parseInt(parts[0], 10), parts[1]);
      };
    });
  }catch(e){
    tb.innerHTML = '<tr><td colspan="7"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

async function toggleArchiveMemberStatus(items){
  try{
    var r = await api("PUT", ARCHIVE_API + "/members", { items: items });
    showMsg(r.message || "已更新");
    loadArchiveMembers();
  }catch(e){
    showMsg("操作失败：" + e.message, "error");
  }
}

async function delArchiveMember(id, userid){
  if(!confirm("移除存档员工「" + userid + "」？移除后该员工参与的新会话不再落库。")) return;
  try{
    var r = await api("DELETE", ARCHIVE_API + "/members/" + id);
    showMsg(r.message || "已移除");
    loadArchiveMembers();
  }catch(e){
    showMsg("移除失败：" + e.message, "error");
  }
}

/* ---------- 存档员工：通讯录搜索圈选弹窗 ---------- */
async function loadArchivePicker(p){
  if(p !== undefined) archpickPage = p;
  var url = SYNC_API + "/members?page=" + archpickPage + "&page_size=10";
  var kw = $("archpick-kw").value.trim();
  if(kw) url += "&keyword=" + encodeURIComponent(kw);
  var tb = $("tb-archpick");
  try{
    var data = await api("GET", url);
    archpickTotalPages = Math.max(1, Math.ceil(data.total / 10));
    if(archpickPage > archpickTotalPages) archpickPage = archpickTotalPages;
    $("archpick-total").textContent = "共 " + data.total + " 条";
    $("archpick-cur").textContent = archpickPage + " / " + archpickTotalPages;
    $("archpick-prev").disabled = archpickPage <= 1;
    $("archpick-next").disabled = archpickPage >= archpickTotalPages;
    if(!data.items.length){
      tb.innerHTML = '<tr><td colspan="5"><div class="empty">未搜索到成员</div></td></tr>';
      return;
    }
    tb.innerHTML = data.items.map(function(m){
      var checked = archpickSel[m.wecom_userid] ? " checked" : "";
      return "<tr>"
        + '<td><input type="checkbox" class="archpick-cb" data-userid="' + esc(m.wecom_userid) + '"' + checked + '></td>'
        + "<td>" + esc(m.name) + "</td>"
        + "<td>" + esc(m.wecom_userid) + "</td>"
        + "<td>" + (m.department_names && m.department_names.length ? esc(m.department_names.join("、")) : "—") + "</td>"
        + "<td>" + (m.status === 1 ? '<span class="tag success">在职</span>' : '<span class="tag neutral">离职</span>') + "</td>"
        + "</tr>";
    }).join("");
    Array.prototype.forEach.call(tb.querySelectorAll(".archpick-cb"), function(cb){
      cb.addEventListener("change", function(){
        var uid = cb.dataset.userid;
        if(cb.checked){
          var row = data.items.filter(function(x){ return x.wecom_userid === uid; })[0];
          if(row) archpickSel[uid] = { wecom_userid: uid, name: row.name, department_names: row.department_names };
        }else{
          delete archpickSel[uid];
        }
      });
    });
  }catch(e){
    tb.innerHTML = '<tr><td colspan="5"><div class="empty">搜索失败：' + esc(e.message) + '</div></td></tr>';
  }
}

async function confirmArchivePick(){
  var uids = Object.keys(archpickSel);
  if(!uids.length){ archAlert($("archpick-result"), "error", "请先勾选要添加的员工"); return; }
  var scope = $("archpick-scope").value;
  var items = uids.map(function(u){ return { wecom_userid: u, scope: scope, status: 1 }; });
  btnLoading($("btn-archpick-ok"), true, "添加中...");
  try{
    var r = await api("PUT", ARCHIVE_API + "/members", { items: items });
    archAlert($("archpick-result"), "success", r.message || "已添加");
    archpickSel = {};
    $("archpick-all").checked = false;
    setTimeout(function(){
      closeModal("m-archmember");
      loadArchiveMembers(1);
    }, 600);
  }catch(e){
    archAlert($("archpick-result"), "error", "添加失败：" + e.message);
  }finally{
    btnLoading($("btn-archpick-ok"), false, "添加所选");
  }
}

/* ---------- 事件绑定（页面元素常驻 DOM，直接绑定） ---------- */
$("btn-arch-refresh").onclick = function(){ loadArchiveConfig(); };
$("btn-arch-save").onclick = saveArchiveConfig;
$("btn-arch-search").onclick = function(){ loadArchiveMembers(1); };
$("arch-kw").addEventListener("keydown", function(e){ if(e.key === "Enter") loadArchiveMembers(1); });
$("archm-prev").onclick = function(){ if(archmPage > 1) loadArchiveMembers(archmPage - 1); };
$("archm-next").onclick = function(){ if(archmPage < archmTotalPages) loadArchiveMembers(archmPage + 1); };

$("btn-arch-add").onclick = function(){
  archpickSel = {};
  $("archpick-kw").value = "";
  $("archpick-result").style.display = "none";
  openModal("m-archmember");
  loadArchivePicker(1);
};
$("btn-archpick-search").onclick = function(){ loadArchivePicker(1); };
$("archpick-kw").addEventListener("keydown", function(e){ if(e.key === "Enter") loadArchivePicker(1); });
$("archpick-prev").onclick = function(){ if(archpickPage > 1) loadArchivePicker(archpickPage - 1); };
$("archpick-next").onclick = function(){ if(archpickPage < archpickTotalPages) loadArchivePicker(archpickPage + 1); };
$("archpick-all").onchange = function(){
  var on = $("archpick-all").checked;
  Array.prototype.forEach.call(document.querySelectorAll(".archpick-cb"), function(cb){
    cb.checked = on;
    var uid = cb.dataset.userid;
    if(on && !archpickSel[uid]){
      /* 仅标记 userid，姓名等信息在确认提交时无需展示，后端自行校验存在性 */
      archpickSel[uid] = { wecom_userid: uid };
    }else if(!on){
      delete archpickSel[uid];
    }
  });
};
$("btn-archpick-ok").onclick = confirmArchivePick;

/* ==================== N1 M2：成员操作日志看板（/api/v1/wecom/oper-log） ====================
   区间 chip 复用门店页模式；T-1 口径（昨日为最新统计日）；op_type 显示官方中文名（与后端 oper_types.py 对齐）；
   同步按钮 POST /sync/oper-log（默认昨日；补拉任意次安全，detail_hash 幂等）。 */
var OPERLOG_API = "/api/v1/wecom/oper-log";
var operRange = null;                                    /* {start,end} ISO 含两端 */
var operAlert = { page: 1, total: 0, pages: 1 };
var operDetail = { page: 1, total: 0, pages: 1, pageSize: 10 }; /* D3-2 */
/* 表脚分页增强绑定（D3-2）：必须在 operDetail 赋值之后，getSize() 顶层立即执行 */
enhancePager("cust", {
  getSize: function(){ return custPageSize; }, setSize: function(n){ custPageSize = n; },
  getPages: function(){ return custTotalPages; }, setPage: function(n){ custPage = n; },
  reload: function(){ loadCustomers(); }
});
enhancePager("group", {
  getSize: function(){ return groupPageSize; }, setSize: function(n){ groupPageSize = n; },
  getPages: function(){ return groupTotalPages; }, setPage: function(n){ groupPage = n; },
  reload: function(){ loadGroups(); }
});
enhancePager("oper-detail", {
  getSize: function(){ return operDetail.pageSize; }, setSize: function(n){ operDetail.pageSize = n; },
  getPages: function(){ return operDetail.pages; }, setPage: function(n){ operDetail.page = n; },
  reload: function(){ loadOperDetail(); }
});
var _operMembersLoaded = false;
var _operCsvBuilding = false;
/* op_type 枚举映射（企微 100178 官方；2026-11-30 线上真实数据校准固化，
   2026-12-04 与后端 app/oper_types.py 对齐——两边内容必须一致，勿单边改）。
   后端唯一来源 = /api/v1/wecom/alert-board/oper-types；未知码兜底「类型 N」。 */
var OPERLOG_TYPE_LABELS = {
  1: "添加外部联系人", 2: "删除外部联系人", 3: "标记企业客户", 4: "新设备登录",
  5: "更换手机号", 6: "绑定微信号", 7: "换绑微信号", 8: "邀请成员", 9: "封禁登录",
  11: "修改昵称", 12: "修改姓名", 13: "副设备登录", 15: "确认高级功能订单",
  16: "应用变更", 17: "确认会话内容存档订单", 20: "封禁互通", 21: "锁定设备",
  22: "解锁设备"
};
function operTypeLabel(t){ return OPERLOG_TYPE_LABELS[t] || ("类型 " + t); }
function operRuleLabel(code){
  if(code === "R_DEL_MEMBER") return "删除客户·单员工>10";
  if(code === "R_DEL_COMPANY") return "删除客户·全司>50";
  if(code === "R_NEW_DEVICE") return "新设备登录·单员工>3";
  if(code === "R_DEVICE_LOCK") return "锁定设备·全司>10人";
  return code;
}

/* —— 区间工具（镜像门店页；_yesterdayISO/_capYesterday/fmtDateISO 复用） —— */
function operRangeFromMode(){
  var mode = $("oper-date-tag").dataset.rangeMode || "d7";
  var ys = _yesterdayISO();
  if(mode === "d7"){
    var s = new Date(); s.setDate(s.getDate() - 7);
    return { start: fmtDateISO(s), end: ys };
  }
  if(mode === "day"){
    /* 按日（20261204a）：单日统计；未选/未来日期钳制到昨日（T-1 口径） */
    var dv = $("oper-day").value;
    if(!dv || dv > ys) dv = ys;
    return { start: dv, end: dv };
  }
  if(mode === "week"){
    var v = ($("oper-week").value || "").split("|");
    return v.length === 2 ? { start: v[0], end: v[1] } : { start: ys, end: ys };
  }
  if(mode === "month"){
    var m = $("oper-month").value;
    if(!m) return { start: ys, end: ys };
    var y = parseInt(m.slice(0, 4), 10), mo = parseInt(m.slice(5, 7), 10) - 1;
    return { start: fmtDateISO(new Date(y, mo, 1)), end: _capYesterday(new Date(y, mo + 1, 0)) };
  }
  if(mode === "year"){
    return $("oper-year").value
      ? { start: $("oper-year").value + "-01-01", end: _capYesterday(new Date(parseInt($("oper-year").value, 10), 11, 31)) }
      : { start: ys, end: ys };
  }
  return operRange;   /* custom：应用按钮写入 */
}

function _operRangeQuery(){
  var r = operRange || operRangeFromMode();
  return (r && r.start && r.end) ? "&start=" + r.start + "&end=" + r.end : "";
}

/* —— 看板级门店筛选（20261204a）：概览/趋势/类型分布/预警/明细共用；
   value="0" 即 HO（未匹配门店成员）——注意字符串 "0" 为真值，不能用 (s ?) 判断 —— */
function _operStoreQuery(){
  var s = $("oper-store") ? $("oper-store").value : "";
  return (s !== "") ? "&store_dept_id=" + encodeURIComponent(s) : "";
}

/* —— 看板整体加载 —— */
function loadOperLogBoard(){
  operRange = operRangeFromMode();
  loadOperOverview();
  operAlert.page = 1; operDetail.page = 1;
  loadOperAlerts();
  loadOperDetail();
  if(!_operMembersLoaded){ _operMembersLoaded = true; fillOperDetailOptions(); }
}

async function loadOperOverview(){
  try{
    var data = await api("GET", OPERLOG_API + "/overview?1=1" + _operRangeQuery() + _operStoreQuery());
    $("oper-date-tag").textContent = "统计区间 " + data.start_date + " ~ " + data.end_date;
    renderOperOverview(data);
  }catch(e){
    $("oper-date-tag").textContent = "统计区间 —";
    $("oper-an-wrap").innerHTML = '<div class="empty" style="padding:40px 0">操作日志概览加载失败：' + esc(e.message) + '</div>';
  }
}

function renderOperOverview(data){
  var wrap = $("oper-an-wrap");
  var noData = !data.total_cnt && !data.member_cnt;
  var kpis = [
    { label: "操作次数", num: fmtNum(data.total_cnt), sub2: "区间合计（日汇总口径）", mom: data.mom_total, good: true },
    { label: "操作成员数", num: fmtNum(data.member_cnt), sub2: "区间去重人数", mom: data.mom_member, good: true },
    { label: "人均操作次数", num: String(data.per_user_avg), sub2: "操作次数 ÷ 操作成员数" },
    { label: "预警数", num: fmtNum(data.alert_cnt), sub2: "4 条规则触发条数", good: false },
    { label: "高风险预警", num: fmtNum(data.high_cnt), sub2: "删除客户超阈值（已剔除交接）", good: false }
  ];
  var kpiHtml = kpis.map(function(k){
    var badge = (k.mom === undefined || k.mom === null) ? ""
      : " " + momBadgePeriod(k.mom, k.good);
    return '<div class="kpi"><div class="kpi-label">' + esc(k.label) + '</div>'
      + '<div class="kpi-num">' + esc(k.num) + '</div>'
      + '<div class="kpi-sub">' + esc(k.sub2) + badge + '</div></div>';
  }).join("");
  var html = '<div class="card">'
    + '<div class="card-hd"><div class="card-title">区间概览'
    + '<small>环比 vs 上一等长周期（' + esc(data.prev_window.start_date) + ' ~ ' + esc(data.prev_window.end_date) + '）</small></div></div>'
    + '<div class="kpi-grid kpi-5">' + kpiHtml + '</div></div>';
  wrap.innerHTML = html;
  if(noData){
    wrap.innerHTML += '<div class="card" style="margin-top:12px"><div class="empty" style="padding:30px 0">该区间暂无操作日志数据——每日 04:00 自动拉取昨日；可点右上「同步昨日」手动补拉（幂等）</div></div>';
    return;
  }
  loadOperTrendAndTypes();
}

async function loadOperTrendAndTypes(){
  try{
    var trend = await api("GET", OPERLOG_API + "/trend?1=1" + _operRangeQuery() + _operStoreQuery());
    var types = await api("GET", OPERLOG_API + "/types?1=1" + _operRangeQuery() + _operStoreQuery());
    var html = "";
    var dates = (trend.items || []).map(function(p){ return String(p.oper_date).slice(5); });
    if(dates.length > 1){
      var all = trend.items.map(function(p){ return p.all_cnt || 0; });
      var risk = trend.items.map(function(p){ return p.risk_cnt || 0; });
      html += '<div class="card" style="margin-top:12px">'
        + '<div class="card-hd"><div class="card-title">区间趋势'
        + '<small>' + esc(dates[0]) + ' ~ ' + esc(dates[dates.length - 1]) + '，缺统计日按 0 计</small></div></div>'
        + '<div class="store-spark-row">'
        + '<div class="spark-block"><div class="spark-hd">操作次数 <b>' + fmtNum(all[all.length - 1]) + '</b></div>'
        + sparkSVG(all, 420, 80, "var(--primary)", dates, "操作次数") + '</div>'
        + '<div class="spark-block"><div class="spark-hd">预警数 <b>' + fmtNum(risk[risk.length - 1]) + '</b></div>'
        + sparkSVG(risk, 420, 80, "var(--text-3)", dates, "预警数") + '</div>'
        + '</div></div>';
    }
    /* 类型分布：div 宽度百分比条形（无依赖） */
    var items = types.items || [];
    if(items.length){
      var maxCnt = Math.max.apply(null, items.map(function(x){ return x.cnt || 0; })) || 1;
      var bars = items.map(function(x){
        var pct = Math.max(2, Math.round((x.cnt || 0) / maxCnt * 100));
        return '<div style="display:flex;align-items:center;gap:10px;margin:6px 0">'
          + '<div style="width:110px;text-align:right;color:var(--text-2);font-size:12px">' + esc(operTypeLabel(x.oper_type)) + '</div>'
          + '<div style="flex:1;height:14px;background:var(--fill-hover);border-radius:7px;overflow:hidden">'
          + '<div style="width:' + pct + '%;height:100%;background:var(--primary);border-radius:7px"></div></div>'
          + '<div style="width:150px;font-size:12px;color:var(--text-1)">' + fmtNum(x.cnt) + ' 次 / ' + fmtNum(x.user_cnt) + ' 人</div>'
          + '</div>';
      }).join("");
      html += '<div class="card" style="margin-top:12px">'
        + '<div class="card-hd"><div class="card-title">操作类型分布'
        + '<small>区间合计 · 操作类型显示企微官方中文名（18 种）</small></div></div>'
        + '<div style="padding:10px 4px">' + bars + '</div></div>';
    }
    $("oper-an-wrap").insertAdjacentHTML("beforeend", html);
  }catch(e){ /* 趋势/分布失败不打断概览 */ }
}

/* —— 预警列表 —— */
function _operAlertDetailText(detail){
  try{
    var d = JSON.parse(detail || "{}");
    if(d.items && d.items.length){
      return d.items.map(function(x){ return operTypeLabel(x.oper_type) + " ×" + x.cnt; }).join("；");
    }
    if(d.oper_type != null) return operTypeLabel(d.oper_type) + " 全公司日总量 " + d.total + "（阈值 " + d.threshold + "）";
  }catch(e){ /* 原 JSON 直显 */ }
  return String(detail || "").slice(0, 120);
}

async function loadOperAlerts(){
  /* 空值不传参：后端 pattern 校验空串会 422（2026-11-30 线上「操作预警加载失败」根因） */
  var st = $("oper-alert-status").value || "", lv = $("oper-alert-level").value || "";
  var url = OPERLOG_API + "/alerts?page=" + operAlert.page + "&page_size=10" + _operRangeQuery() + _operStoreQuery()
    + (st ? "&status=" + st : "") + (lv ? "&level=" + lv : "");
  try{
    var data = await api("GET", url);
    operAlert.total = data.total || 0;
    operAlert.pages = Math.max(1, Math.ceil(operAlert.total / 10));
    if(operAlert.page > operAlert.pages){ operAlert.page = operAlert.pages; return loadOperAlerts(); }
    $("oper-alert-total").textContent = "共 " + operAlert.total + " 条";
    $("oper-alert-cur-page").textContent = operAlert.page + " / " + operAlert.pages;
    $("oper-alert-prev").disabled = operAlert.page <= 1;
    $("oper-alert-next").disabled = operAlert.page >= operAlert.pages;
    var tb = $("tb-oper-alert");
    if(!(data.items || []).length){
      tb.innerHTML = '<tr><td colspan="8"><div class="empty">该筛选条件下暂无预警</div></td></tr>';
      return;
    }
    tb.innerHTML = data.items.map(function(a){
      var levelTag = a.level === "high" ? '<span class="tag danger">高</span>' : '<span class="tag warning">中</span>'; /* 3.4：P2 警告用 warning，不再用灰 */
      var statusTag = alertDispTag(operDispSt(a.status), a.handled_by, a.handled_at); /* V1.05 四态（只读区块，处置在预警中心页） */
      var member = a.userid === "__company__" ? '<span class="cell-main">全公司</span>'
        : '<span class="cell-main">' + esc(a.member_name || a.userid)
          + (a.member_name ? '<span class="cell-sub" style="margin:0 0 0 2px">' + esc(a.userid) + '</span>' : '') + '</span>';
      return "<tr>"
        + "<td>" + esc(a.oper_date) + "</td>"
        + "<td>" + esc(a.rule_code) + '<span class="cell-sub" style="margin:0 0 0 2px">' + esc(operRuleLabel(a.rule_code)) + '</span></td>'
        + "<td>" + member + "</td>"
        + "<td>" + esc(a.store_name || "—") + "</td>"
        + "<td>" + esc(a.dept_names || "—") + "</td>"
        + "<td>" + levelTag + "</td>"
        + '<td style="max-width:260px;word-break:break-all">' + esc(_operAlertDetailText(a.detail)) + "</td>"
        + "<td>" + statusTag + "</td>"
        + "</tr>";
    }).join("");
  }catch(e){
    $("tb-oper-alert").innerHTML = '<tr><td colspan="8"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}
function operAlertSearch(){ operAlert.page = 1; loadOperAlerts(); }
function operAlertGo(d){
  var p = operAlert.page + d;
  if(p < 1 || p > operAlert.pages) return;
  operAlert.page = p;
  loadOperAlerts();
}

/* —— 明细列表 —— */
async function fillOperDetailOptions(){
  /* 类型下拉：静态枚举（20261130n 固化口径）——此前下拉从未填充（只有「全部类型」） */
  try{
    var tsel = $("oper-detail-type");
    var topts = '<option value="">全部类型</option>';
    Object.keys(OPERLOG_TYPE_LABELS).forEach(function(code){
      topts += '<option value="' + esc(code) + '">' + esc(OPERLOG_TYPE_LABELS[code]) + '</option>';
    });
    tsel.innerHTML = topts;
  }catch(e){ /* 类型下拉失败不阻断 */ }
  try{
    var data = await api("GET", OPERLOG_API + "/members");
    var sel = $("oper-detail-member");
    sel.innerHTML = '<option value="">全部成员</option>' + (data.items || []).map(function(m){
      return '<option value="' + esc(m.userid) + '">' + esc(m.name || m.userid) + '</option>';
    }).join("");
  }catch(e){ /* 下拉失败不阻断 */ }
  /* 门店下拉（20261204a）：看板级共享 #oper-store（概览/趋势/分布/预警/明细统一
     门店筛选），操作日志域专用 /store-options（scope 感知，权限=operlog:read）；
     首个选项为 HO（dept_id=0，未匹配门店成员） */
  try{
    var sd = await api("GET", OPERLOG_API + "/store-options");
    var ssel = $("oper-store");
    if(ssel){
      ssel.innerHTML = '<option value="">全部门店</option>' + (sd.items || []).map(function(s){
        return '<option value="' + esc(s.dept_id) + '">' + esc(s.name) + '</option>';
      }).join("");
    }
  }catch(e){ /* 门店下拉失败不阻断 */ }
}

function _operDetailFilterQuery(){
  /* 门店筛选已上移为看板级 #oper-store（_operStoreQuery，loadOperDetail 拼接） */
  var t = $("oper-detail-type").value, u = $("oper-detail-member").value, kw = $("oper-detail-kw").value.trim();
  return (t ? "&oper_type=" + t : "") + (u ? "&userid=" + encodeURIComponent(u) : "")
    + (kw ? "&keyword=" + encodeURIComponent(kw) : "");
}

async function loadOperDetail(){
  var url = OPERLOG_API + "/detail?page=" + operDetail.page + "&page_size=" + operDetail.pageSize + _operRangeQuery()
    + _operStoreQuery() + _operDetailFilterQuery();
  try{
    var data = await api("GET", url);
    operDetail.total = data.total || 0;
    operDetail.pages = Math.max(1, Math.ceil(operDetail.total / operDetail.pageSize));
    if(operDetail.page > operDetail.pages){ operDetail.page = operDetail.pages; return loadOperDetail(); }
    $("oper-detail-total").textContent = "共 " + operDetail.total + " 条";
    $("oper-detail-cur-page").textContent = operDetail.page + " / " + operDetail.pages;
    $("oper-detail-prev").disabled = operDetail.page <= 1;
    $("oper-detail-next").disabled = operDetail.page >= operDetail.pages;
    var tb = $("tb-oper-detail");
    if(!(data.items || []).length){
      tb.innerHTML = '<tr><td colspan="6"><div class="empty">该区间暂无操作明细</div></td></tr>';
      return;
    }
    tb.innerHTML = data.items.map(function(r){
      var name = r.member_name || r.userid;
      var summary = String(r.payload || "");
      try{
        var p = JSON.parse(summary);
        var skip = { userid: 1, op_userid: 1, time: 1, oper_time: 1, oper_type: 1, op_type: 1 };
        summary = Object.keys(p).filter(function(k){ return !skip[k]; }).map(function(k){
          return k + "=" + String(p[k]).slice(0, 24);
        }).join("；") || "—";
      }catch(e){ /* 原文截断 */ }
      if(summary.length > 80) summary = summary.slice(0, 80) + "…";
      return "<tr>"
        + "<td>" + esc(String(r.oper_time).slice(0, 19)) + "</td>"
        + '<td><span class="cell-main">' + esc(name)
          + (r.member_name ? '<span class="cell-sub" style="margin:0 0 0 2px">' + esc(r.userid) + '</span>' : '') + '</span></td>'
        + "<td>" + esc(r.store_name || "—") + "</td>"
        + "<td>" + esc(r.dept_names || "—") + "</td>"
        + "<td>" + esc(operTypeLabel(r.oper_type)) + "</td>"
        + '<td style="max-width:280px;word-break:break-all" title="' + esc(r.payload || "") + '">' + esc(summary) + "</td>"
        + "</tr>";
    }).join("");
  }catch(e){
    $("tb-oper-detail").innerHTML = '<tr><td colspan="6"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}
function operDetailSearch(){ operDetail.page = 1; loadOperDetail(); }
function operDetailReset(){
  $("oper-detail-type").value = ""; $("oper-detail-member").value = ""; $("oper-detail-kw").value = "";
  operDetail.page = 1; loadOperDetail();
}
function operDetailGo(d){
  var p = operDetail.page + d;
  if(p < 1 || p > operDetail.pages) return;
  operDetail.page = p;
  loadOperDetail();
}

/* —— 明细 CSV 导出（复用门店页分页循环口径，上限 5000 行） —— */
async function operExportCsv(){
  if(_operCsvBuilding) return;
  _operCsvBuilding = true;
  try{
    var rows = [], page = 1, total = 0;
    while(page <= 50){
      var data = await api("GET", OPERLOG_API + "/detail?page=" + page + "&page_size=100"
        + _operRangeQuery() + _operStoreQuery() + _operDetailFilterQuery());
      total = data.total || 0;
      (data.items || []).forEach(function(r){
        rows.push([String(r.oper_time).slice(0, 19), r.member_name || "", r.userid,
          r.store_name || "", r.dept_names || "", operTypeLabel(r.oper_type), String(r.payload || "")]);
      });
      if(page * 100 >= total || !(data.items || []).length) break;
      page++;
    }
    var header = ["操作时间", "成员姓名", "成员userid", "所属门店", "部门", "操作类型", "记录详情"];
    var csv = "\uFEFF" + header.join(",") + "\n" + rows.map(function(r){
      return r.map(function(c){ return '"' + String(c == null ? "" : c).replace(/"/g, '""') + '"'; }).join(",");
    }).join("\n");
    var blob = new Blob([csv], { type: "text/csv;charset=utf-8" });
    var a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    var range = operRange || operRangeFromMode();
    a.download = "操作明细_" + (range && range.start ? range.start + "~" + range.end : "all") + ".csv";
    a.click();
    URL.revokeObjectURL(a.href);
    showMsg("已导出 " + rows.length + " 条（上限 5000）", "success");
  }catch(e){
    showMsg("导出失败：" + e.message, "error");
  }finally{
    _operCsvBuilding = false;
  }
}

/* —— 同步昨日（POST /sync/oper-log，默认 T-1；需 wecom:sync:trigger 权限） —— */
$("btn-oper-sync").onclick = async function(){
  try{
    var r = await api("POST", SYNC_API + "/oper-log", {});
    showMsg(r.message || ("同步任务 #" + r.task_id + " 已开始"), "success");
  }catch(e){
    showMsg("触发同步失败：" + e.message, "error");
  }
};
$("btn-oper-refresh").onclick = function(){ loadOperLogBoard(); };

/* —— 区间筛选事件（镜像门店页） —— */
$("oper-date-tag").dataset.rangeMode = "d7";
$("oper-day").max = _yesterdayISO();          /* 按日上限=昨日（T-1） */
buildStoreWeekOptions($("oper-week"));
buildMonthOptions($("oper-month"));
buildStoreYearOptions($("oper-year"));

Array.prototype.forEach.call(document.querySelectorAll('#page-operlog .chip[data-range]'), function(chip){
  chip.onclick = function(){
    Array.prototype.forEach.call(document.querySelectorAll('#page-operlog .chip[data-range]'), function(c){
      c.classList.toggle("active", c === chip);
    });
    var mode = chip.dataset.range;
    $("oper-date-tag").dataset.rangeMode = mode;
    $("oper-range-pickers").hidden = (mode === "d7");
    $("oper-day").hidden = mode !== "day";
    $("oper-week").hidden = mode !== "week";
    $("oper-month").hidden = mode !== "month";
    $("oper-year").hidden = mode !== "year";
    var isCustom = mode === "custom";
    $("oper-start").hidden = !isCustom;
    $("oper-end").hidden = !isCustom;
    $("btn-oper-apply").hidden = !isCustom;
    if(mode !== "custom"){ operRange = operRangeFromMode(); loadOperLogBoard(); }
  };
});
$("oper-day").onchange = function(){ operRange = operRangeFromMode(); loadOperLogBoard(); };
$("oper-week").onchange = function(){ operRange = operRangeFromMode(); loadOperLogBoard(); };
$("oper-month").onchange = function(){ operRange = operRangeFromMode(); loadOperLogBoard(); };
$("oper-year").onchange = function(){ operRange = operRangeFromMode(); loadOperLogBoard(); };
$("oper-store").onchange = function(){ operAlert.page = 1; operDetail.page = 1; loadOperLogBoard(); };
$("btn-oper-apply").onclick = function(){
  if($("oper-date-tag").dataset.rangeMode !== "custom"){
    operRange = operRangeFromMode(); loadOperLogBoard(); return;
  }
  var s = $("oper-start").value, e = $("oper-end").value;
  if(!s || !e){ showMsg("请选择自定义起止日期", "error"); return; }
  if(s > e){ showMsg("起始日不能晚于截止日", "error"); return; }
  operRange = { start: s, end: e };
  loadOperLogBoard();
};
$("oper-alert-status").onchange = function(){ operAlertSearch(); };
$("oper-alert-level").onchange = function(){ operAlertSearch(); };
$("oper-detail-kw").addEventListener("keydown", function(e){ if(e.key === "Enter") operDetailSearch(); });

/* ==================== 朋友圈门店日报（feat/moment-store-daily，20261201a） ====================
   数据源 GET /api/v1/wecom/stats/store-moment-daily（区间≤366天，行级可见门店）；
   手动补拉 POST /api/v1/wecom/moments/sync-store-daily（缺省昨日，幂等）；
   结构镜像门店分析页（chip 区间 + KPI + 趋势 + 明细分页 + CSV 导出），预警区块
   直接使用响应内嵌 warnings（省一次 /moments/alerts 调用）。 */
var MSD_API = STAT_API + "/store-moment-daily";
var msdState = { page: 1, pageSize: 20, total: 0, range: null, storeLoaded: false, csvBusy: false };

function msdRangeFromMode(){
  var mode = $("msd-date-tag").dataset.rangeMode || "d7";
  var ys = _yesterdayISO();
  if(mode === "d7"){
    var s0 = new Date(); s0.setDate(s0.getDate() - 7);
    return { start: fmtDateISO(s0), end: ys };
  }
  if(mode === "week"){
    var v = ($("msd-week").value || "").split("|");
    return v.length === 2 ? { start: v[0], end: v[1] } : { start: ys, end: ys };
  }
  if(mode === "month"){
    return $("msd-month").value ? storeMonthRange($("msd-month").value) : { start: ys, end: ys };
  }
  if(mode === "year"){
    return $("msd-year").value ? storeYearRange($("msd-year").value) : { start: ys, end: ys };
  }
  return msdState.range || { start: ys, end: ys };
}

function msdRangeQuery(){
  var r = msdRangeFromMode();
  return "start_date=" + r.start + "&end_date=" + r.end;
}

async function fillMsdStoreOptions(){
  if(msdState.storeLoaded) return;
  try{
    var data = await api("GET", GROUP_API + "/store-options?for_menu=1");
    var sel = $("msd-store");
    (data.items || []).forEach(function(st){
      var op = document.createElement("option");
      op.value = st.dept_id;
      op.textContent = st.name;
      sel.appendChild(op);
    });
    msdState.storeLoaded = true;
  }catch(e){
    console.warn("msd store-options failed:", e);   /* 下拉加载失败静默 */
  }
}

async function loadMomentDaily(){
  fillMsdStoreOptions();   /* fire-and-forget 填门店下拉 */
  var wrap = $("msd-wrap");
  var url = MSD_API + "?" + msdRangeQuery()
    + "&page=" + msdState.page + "&page_size=" + msdState.pageSize;
  var sid = $("msd-store").value;
  if(sid) url += "&store_dept_id=" + encodeURIComponent(sid);
  var r = msdRangeFromMode();
  $("msd-date-tag").textContent = "统计区间 " + r.start + " ~ " + r.end;
  try{
    var data = await api("GET", url);
    msdState.total = data.total || 0;
    renderMsdBoard(data, r);
  }catch(e){
    wrap.innerHTML = '<div class="empty" style="padding:40px 0">门店日报加载失败：'
      + (e.status === 403 ? "无统计看板权限（wecom:stat:read）" : esc(e.message)) + "</div>";
  }
}

function renderMsdBoard(data, range){
  var wrap = $("msd-wrap");
  var sm = data.summary || {};
  var readyTag = sm.today_data_ready === false
    ? ' <span style="color:var(--warning)">⚠ 区间末日数据尚未落库（每日 08:50 拉取 T-1）</span>' : "";
  /* 12 指标卡（口径B：企业发表=成员×任务对数；送达率/触达变化为派生） */
  var visMom = (sm.prev_visible_cnt > 0 && sm.visible_cnt != null)
    ? Math.round((sm.visible_cnt - sm.prev_visible_cnt) / sm.prev_visible_cnt * 1000) / 10 : null;
  var kpis = [
    { label: "客户可见人次", num: fmtNum(sm.visible_cnt), sub2: "企业+个人发表", mom: visMom, good: true },
    { label: "送达人次", num: fmtNum(sm.delivered_cnt), sub2: "客户收到并确认" },
    { label: "未送达人次", num: fmtNum(sm.undelivered_cnt), sub2: "Σ max(0, 可见−送达)" },
    { label: "送达率", num: sm.deliver_rate == null ? "—" : sm.deliver_rate + "%",
      sub2: sm.prev_deliver_rate == null ? "派生列（Σ送达/Σ可见）" : "上期 " + sm.prev_deliver_rate + "%" },
    { label: "企业发表(曝光)", num: fmtNum(sm.corp_cnt), sub2: "口径B：成员×任务对数" },
    { label: "个人发表条数", num: fmtNum(sm.personal_cnt), sub2: "create_type=1 对数" },
    { label: "企业可见人次", num: fmtNum(sm.corp_visible), sub2: "企业发表产生" },
    { label: "个人可见人次", num: fmtNum(sm.personal_visible), sub2: "个人发表产生" },
    { label: "发表员工数", num: fmtNum(sm.sender_cnt), sub2: "去重 userid" },
    { label: "评论数", num: fmtNum(sm.comment_cnt), sub2: "客户互动" },
    { label: "点赞数", num: fmtNum(sm.like_cnt), sub2: "客户互动" },
    { label: "触达变化", num: sm.reach_change_pct == null ? "—"
      : (sm.reach_change_pct >= 0 ? "↑" : "↓") + Math.abs(sm.reach_change_pct) + "%",
      sub2: "日均可见 vs 前等长窗口（剔除0值日）" }
  ];
  var kpiHtml = kpis.map(function(k){
    var badge = (k.mom === undefined || k.mom === null) ? "" : " " + momBadgePeriod(k.mom, k.good !== false);
    return '<div class="kpi"><div class="kpi-label">' + esc(k.label) + "</div>"
      + '<div class="kpi-num">' + esc(k.num) + "</div>"
      + '<div class="kpi-sub">' + esc(k.sub2) + badge + "</div></div>";
  }).join("");
  /* 趋势卡：可见/送达双线 + 送达率折线（复用 sparkSVG 悬浮委托） */
  var trend = data.trend || [];
  var sparkHtml = "";
  if(trend.length > 1){
    var vis = trend.map(function(t0){ return t0.visible_cnt || 0; });
    var del = trend.map(function(t0){ return t0.delivered_cnt || 0; });
    var rate = trend.map(function(t0){ return t0.deliver_rate || 0; });
    var dates = trend.map(function(t0){ return String(t0.stat_date).slice(5); });
    sparkHtml = '<div class="card" style="margin-top:12px">'
      + '<div class="card-hd"><div class="card-title">区间趋势<small>' + esc(range.start) + " ~ " + esc(range.end)
      + "，缺统计日按 0 计</small>" + readyTag + "</div></div>"
      + '<div class="store-spark-row">'
      + '<div class="spark-block"><div class="spark-hd">客户可见人次 <b>' + fmtNum(vis[vis.length - 1]) + "</b></div>"
      + sparkSVG(vis, 340, 80, "var(--primary)", dates, "客户可见人次") + "</div>"
      + '<div class="spark-block"><div class="spark-hd">送达人次 <b>' + fmtNum(del[del.length - 1]) + "</b></div>"
      + sparkSVG(del, 340, 80, "var(--text-3)", dates, "送达人次") + "</div>"
      + '<div class="spark-block"><div class="spark-hd">送达率 <b>' + (rate[rate.length - 1] || 0) + "%</b></div>"
      + sparkSVG(rate, 340, 80, "var(--primary-light-8)", dates, "送达率%") + "</div>"
      + "</div></div>";
  }
  /* 命中预警区块（响应内嵌 warnings；规则/状态筛选客户端过滤，标记处理走 ack 接口） */
  var warns = data.warnings || [];
  if(msdState.warnRule === undefined){ msdState.warnRule = ""; msdState.warnStatus = ""; }
  var pendingCnt = warns.filter(function(w){ return w.status === 0; }).length;
  var ruleOpts = '<option value="">全部规则</option>'
    + [["deliver_rate_low", "送达率偏低"], ["reach_drop", "触达骤降"], ["reach_spike", "触达大增"]]
      .map(function(p){ return '<option value="' + p[0] + '">' + p[1] + "</option>"; }).join("");
  var statusOpts = '<option value="">全部状态</option><option value="0">待处置</option><option value="3">已认领</option><option value="1">已处理</option><option value="2">已忽略</option>';
  var fwarns = warns.filter(function(w){
    if(msdState.warnRule && w.rule_code !== msdState.warnRule) return false;
    if(msdState.warnStatus !== "" && String(w.status) !== msdState.warnStatus) return false;
    return true;
  });
  var warnHtml = '<div class="card" style="margin-top:12px">'
    + '<div class="card-hd"><div class="card-title">命中预警<small>'
    + "送达率偏低（企业曝光>0 且 <70%）/ 触达骤降 / 触达大增；同规则同日同门店只提醒一次"
    + (pendingCnt ? " · <span style='color:var(--warning)'>未处理 " + pendingCnt + " 条</span>" : "")
    + "</small></div>"
    + '<div style="display:flex;gap:10px;align-items:center">'
    + '<select class="sel w140" id="msd-warn-rule">' + ruleOpts + "</select>"
    + '<select class="sel w140" id="msd-warn-status">' + statusOpts + "</select>"
    + "</div></div>";
  if(fwarns.length){
    warnHtml += '<div class="tbl-wrap"><table class="tbl"><thead><tr>'
      + "<th>数据日期</th><th>规则</th><th>门店</th><th>当前值</th><th>基线</th><th>状态</th><th>说明</th><th>操作</th>"
      + "</tr></thead><tbody>" + fwarns.map(function(w, i){
        /* V1.05：四态展示 + 处置操作走共用弹层（wecom:alert:handle 或 moment:create） */
        var ops = alertDispOps(w.status, "wecom:moment:create", ["claim", "resolve", "ignore"], i);
        return "<tr><td>" + esc(String(w.alert_date)) + "</td>"
          + "<td><span class='tag warning'>" + esc(w.rule_name || w.rule_code) + "</span></td>"
          + "<td>" + esc(w.store_name || ("#" + w.store_dept_id)) + "</td>"
          + "<td>" + fmtNum(w.hit_value) + "</td><td>" + fmtNum(w.baseline_value) + "</td>"
          + "<td>" + alertDispTag(w.status, w.handled_by, w.handled_at) + "</td>"
          + "<td style='min-width:220px'>" + esc(w.detail || "") + "</td>"
          + "<td>" + ops + "</td></tr>";
      }).join("") + "</tbody></table></div>";
  }else{
    warnHtml += '<div class="empty" style="padding:20px 0">'
      + (warns.length ? "当前筛选条件下无预警记录" : "区间内无命中预警") + "</div>";
  }
  warnHtml += "</div>";
  /* 明细表（stat_date 降序分页） */
  var items = data.items || [];
  var totalPages = Math.max(1, Math.ceil(msdState.total / msdState.pageSize));
  var rulesLabel = { deliver_rate_low: "送达率偏低", reach_drop: "触达骤降", reach_spike: "触达大增" };
  var tblHtml = '<div class="card" style="margin-top:12px">'
    + '<div class="card-hd"><div class="card-title">门店×日明细<small>共 ' + msdState.total + " 行 · 每日 08:50 拉取 T-1 落库（覆盖幂等）</small></div>"
    + '<div style="display:flex;gap:10px">'
    + '<button class="btn" onclick="msdExportCsv()">导出 CSV</button></div></div>'
    + '<div class="tbl-wrap"><table class="tbl"><thead><tr>'
    + "<th>数据日期</th><th>门店</th><th>个人发表</th><th>企业发表(曝光)</th><th>发表员工</th>"
    + "<th>可见</th><th>企业可见</th><th>个人可见</th><th>送达</th><th>未送达</th><th>送达率</th>"
    + "<th>评论</th><th>点赞</th><th>命中预警</th></tr></thead><tbody>";
  if(items.length){
    tblHtml += items.map(function(it){
      var rateCell = it.visible_cnt > 0 ? it.deliver_rate + "%" : "—";
      var rules = (it.alert_rules || []).map(function(rc){ return rulesLabel[rc] || rc; }).join("、");
      return "<tr><td>" + esc(String(it.stat_date)) + "</td>"
        + "<td>" + esc(it.store_name || ("#" + it.store_dept_id)) + "</td>"
        + "<td>" + (it.personal_cnt || 0) + "</td><td>" + (it.corp_cnt || 0) + "</td>"
        + "<td>" + (it.sender_cnt || 0) + "</td><td>" + fmtNum(it.visible_cnt) + "</td>"
        + "<td>" + fmtNum(it.corp_visible) + "</td><td>" + fmtNum(it.personal_visible) + "</td>"
        + "<td>" + fmtNum(it.delivered_cnt) + "</td><td>" + fmtNum(it.undelivered_cnt) + "</td>"
        + "<td>" + rateCell + "</td><td>" + (it.comment_cnt || 0) + "</td><td>" + (it.like_cnt || 0) + "</td>"
        + "<td>" + (rules ? "<span class='tag warning'>" + esc(rules) + "</span>" : "—") + "</td></tr>";
    }).join("");
  }else{
    tblHtml += '<tr><td colspan="14"><div class="empty">区间内暂无门店日报数据——点击右上角「立即同步昨日」补拉（或等待每日 08:50 自动同步）</div></td></tr>';
  }
  tblHtml += "</tbody></table></div>"
    + '<div class="pager"><span id="msd-total">共 ' + msdState.total + " 条</span>"
    + '<button class="pg-btn" id="msd-prev"' + (msdState.page <= 1 ? " disabled" : "") + ">‹</button>"
    + '<span id="msd-cur">' + msdState.page + " / " + totalPages + "</span>"
    + '<button class="pg-btn" id="msd-next"' + (msdState.page >= totalPages ? " disabled" : "") + ">›</button></div>"
    + "</div>";
  wrap.innerHTML = '<div class="card"><div class="kpi-grid kpi-5">' + kpiHtml + "</div></div>"
    + sparkHtml + warnHtml + tblHtml;
  $("msd-prev").onclick = function(){ if(msdState.page > 1){ msdState.page--; loadMomentDaily(); } };
  $("msd-next").onclick = function(){
    if(msdState.page < totalPages){ msdState.page++; loadMomentDaily(); }
  };
  /* 预警筛选（客户端过滤）+ 标记处理（ack 后重载看板刷新状态与未处理计数） */
  var wr = $("msd-warn-rule"), ws = $("msd-warn-status");
  if(wr){ wr.value = msdState.warnRule; wr.onchange = function(){ msdState.warnRule = this.value; loadMomentDaily(); }; }
  if(ws){ ws.value = msdState.warnStatus; ws.onchange = function(){ msdState.warnStatus = this.value; loadMomentDaily(); }; }
  bindDispButtons(wrap, "moment", fwarns, function(w){
    return (w.rule_name || w.rule_code) + "｜" + w.alert_date + "｜" + (w.store_name || ("#" + w.store_dept_id));
  }, loadMomentDaily);
}

/* 明细 CSV 导出（分页循环，上限 5000 行，BOM 兼容 Excel 中文） */
async function msdExportCsv(){
  if(msdState.csvBusy) return;
  msdState.csvBusy = true;
  try{
    var rows = [], page = 1, total = 0;
    while(page <= 50){
      var data = await api("GET", MSD_API + "?" + msdRangeQuery()
        + "&page=" + page + "&page_size=100");
      total = data.total || 0;
      (data.items || []).forEach(function(it){
        rows.push([String(it.stat_date), it.store_name || ("#" + it.store_dept_id),
          it.personal_cnt || 0, it.corp_cnt || 0, it.sender_cnt || 0,
          it.visible_cnt || 0, it.corp_visible || 0, it.personal_visible || 0,
          it.delivered_cnt || 0, it.undelivered_cnt || 0,
          it.visible_cnt > 0 ? it.deliver_rate + "%" : "",
          it.comment_cnt || 0, it.like_cnt || 0,
          (it.alert_rules || []).join("、")]);
      });
      if(page * 100 >= total || !(data.items || []).length) break;
      page++;
    }
    var header = ["数据日期", "门店", "个人发表", "企业发表(曝光)", "发表员工", "可见", "企业可见",
      "个人可见", "送达", "未送达", "送达率%", "评论", "点赞", "命中预警"];
    var csv = "\uFEFF" + header.join(",") + "\n" + rows.map(function(r){
      return r.map(function(c){ return '"' + String(c == null ? "" : c).replace(/"/g, '""') + '"'; }).join(",");
    }).join("\n");
    var blob = new Blob([csv], { type: "text/csv;charset=utf-8" });
    var a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    var r = msdRangeFromMode();
    a.download = "朋友圈门店日报_" + r.start + "~" + r.end + ".csv";
    a.click();
    URL.revokeObjectURL(a.href);
    showMsg("已导出 " + rows.length + " 行（上限 5000）", "success");
  }catch(e){
    showMsg("导出失败：" + e.message, "error");
  }finally{
    msdState.csvBusy = false;
  }
}

/* 手动补拉昨日（幂等覆盖，完成后刷新看板；无朋友圈创建权限的角色隐藏按钮，避免必 403） */
if(!canCreateMoment()){ $("btn-msd-sync").style.display = "none"; }
$("btn-msd-sync").onclick = async function(){
  var btn = this;
  btn.disabled = true;
  try{
    var r = await api("POST", MOMENT_API + "/sync-store-daily", {});
    showMsg(r.message || ("补拉完成：落库 " + r.rows + " 行"), r.status === "failed" ? "error" : "success");
    msdState.page = 1;
    loadMomentDaily();
  }catch(e){
    showMsg("补拉失败：" + e.message, "error");
  }finally{
    btn.disabled = false;
  }
};
$("btn-msd-refresh").onclick = function(){ loadMomentDaily(); };
$("msd-store").onchange = function(){ msdState.page = 1; loadMomentDaily(); };

/* —— 区间筛选事件（镜像门店分析页） —— */
$("msd-date-tag").dataset.rangeMode = "d7";
buildStoreWeekOptions($("msd-week"));
buildMonthOptions($("msd-month"));
buildStoreYearOptions($("msd-year"));
Array.prototype.forEach.call(document.querySelectorAll('#page-momentdaily .chip[data-range]'), function(chip){
  chip.onclick = function(){
    Array.prototype.forEach.call(document.querySelectorAll('#page-momentdaily .chip[data-range]'), function(c){
      c.classList.toggle("active", c === chip);
    });
    var mode = chip.dataset.range;
    $("msd-date-tag").dataset.rangeMode = mode;
    $("msd-range-pickers").hidden = (mode === "d7");
    $("msd-week").hidden = mode !== "week";
    $("msd-month").hidden = mode !== "month";
    $("msd-year").hidden = mode !== "year";
    var isCustom = mode === "custom";
    $("msd-start").hidden = !isCustom;
    $("msd-end").hidden = !isCustom;
    $("btn-msd-apply").hidden = !isCustom;
    if(mode !== "custom"){ msdState.page = 1; loadMomentDaily(); }
  };
});
$("msd-week").onchange = function(){ msdState.page = 1; loadMomentDaily(); };
$("msd-month").onchange = function(){ msdState.page = 1; loadMomentDaily(); };
$("msd-year").onchange = function(){ msdState.page = 1; loadMomentDaily(); };
$("btn-msd-apply").onclick = function(){
  if($("msd-date-tag").dataset.rangeMode !== "custom"){
    msdState.page = 1; loadMomentDaily(); return;
  }
  var s0 = $("msd-start").value, e0 = $("msd-end").value;
  if(!s0 || !e0){ showMsg("请选择自定义起止日期", "error"); return; }
  if(s0 > e0){ showMsg("起始日不能晚于截止日", "error"); return; }
  var days = Math.round((new Date(e0) - new Date(s0)) / 86400000) + 1;
  if(days > 366){ showMsg("查询区间最长 366 天", "error"); return; }
  msdState.range = { start: s0, end: e0 };
  msdState.page = 1;
  loadMomentDaily();
};

/* ==================== 数据看板下拉模糊搜索（全部 select 统一启用） ====================
   方案：原生 select 保留为唯一数据源（display:none），外包输入框 + 过滤面板。
   输入关键词 → 包含匹配（不区分大小写）过滤选项；点选回写 select.value 并派发
   change；原有「应用/搜索」按钮交互与取值逻辑零改动。MutationObserver 监听
   option 动态填充（loadStatFilterOptions / buildMonthOptions 等异步写入）自动同步。
   样式全内联（复用 .inp + 原宽度 class），零新增 CSS。 */
function makeSelectSearchable(sel){
  if(sel.dataset.searchable === "1") return;
  sel.dataset.searchable = "1";
  var widthCls = (sel.className.match(/\bw\d+\b/) || [""])[0];
  var wrap = document.createElement("div");
  wrap.style.cssText = "position:relative;display:inline-block;vertical-align:middle";
  var inp = document.createElement("input");
  inp.type = "text";
  inp.className = "inp " + widthCls;
  inp.setAttribute("autocomplete", "off");
  inp.placeholder = "输入关键词筛选";
  var panel = document.createElement("div");
  panel.style.cssText = "position:absolute;top:100%;left:0;z-index:60;background:#fff;"
    + "border:1px solid #D8E0EE;border-radius:6px;box-shadow:0 6px 18px rgba(29,43,69,.15);"
    + "max-height:220px;overflow:auto;display:none;min-width:100%;white-space:nowrap";
  sel.parentNode.insertBefore(wrap, sel);
  wrap.appendChild(inp);
  wrap.appendChild(panel);
  wrap.appendChild(sel);   /* 原 select 收进 wrap（保留为唯一数据源） */
  sel.style.display = "none";

  var items = [];
  function sync(){
    items = [];
    Array.prototype.forEach.call(sel.options, function(op){
      items.push({ value: op.value, text: op.textContent });
    });
    inp.disabled = !!sel.disabled;
    var cur = "";
    for(var i = 0; i < items.length; i++){
      if(items[i].value === sel.value){ cur = items[i].text; break; }
    }
    inp.value = cur;
  }
  function render(filter){
    var kw = (filter || "").toLowerCase();
    panel.innerHTML = "";
    var n = 0;
    for(var i = 0; i < items.length; i++){
      var it = items[i];
      if(kw && it.text.toLowerCase().indexOf(kw) < 0 && String(it.value).toLowerCase().indexOf(kw) < 0) continue;
      n++;
      (function(it){
        var row = document.createElement("div");
        row.textContent = it.text;
        row.style.cssText = "padding:6px 10px;font-size:12px;color:#33415C;cursor:pointer";
        if(it.value === sel.value) row.style.background = "#EEF3FC";
        row.onmouseenter = function(){ row.style.background = "#F2F6FD"; };
        row.onmouseleave = function(){ row.style.background = (it.value === sel.value) ? "#EEF3FC" : ""; };
        row.onmousedown = function(ev){
          ev.preventDefault();
          sel.value = it.value;
          inp.value = it.text;
          panel.style.display = "none";
          try{ sel.dispatchEvent(new Event("change")); }catch(e){}
        };
        panel.appendChild(row);
      })(it);
    }
    if(!n){
      var empty = document.createElement("div");
      empty.textContent = "无匹配选项";
      empty.style.cssText = "padding:6px 10px;font-size:12px;color:#98A6BF";
      panel.appendChild(empty);
    }
  }
  inp.addEventListener("focus", function(){ sync(); render(""); panel.style.display = "block"; });
  inp.addEventListener("input", function(){ render(inp.value.trim()); panel.style.display = "block"; });
  inp.addEventListener("blur", function(){
    setTimeout(function(){ panel.style.display = "none"; }, 150);
  });
  if(window.MutationObserver){
    new MutationObserver(sync).observe(sel, { childList: true });
  }
  sync();
}

/* 启用范围：数据看板（#page-statboard）全部下拉——客户群页签（grp-*）与成员页签
   （stat-*）一次覆盖；选项后续异步填充由 MutationObserver 自动同步 */
(function enhanceStatSelects(){
  Array.prototype.forEach.call(
    document.querySelectorAll("#page-statboard select"),
    function(sel){ makeSelectSearchable(sel); }
  );
})();

/* ==================== 流失明细导出 Excel（SpreadsheetML，零依赖） ====================
   按当前筛选（客户名/成员/门店/日期区间）分页循环拉全量（page_size=100，上限 1 万行，
   超出提示缩小范围），生成 Excel 2003 XML（.xls，mso-application 指令 → Excel/WPS
   直接打开），列与列表一致。 */
function _xlsEsc(s){
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}
function downloadXls(headers, rows, filename){
  var xml = '<?xml version="1.0" encoding="UTF-8"?>'
    + '<?mso-application progid="Excel.Sheet"?>'
    + '<Workbook xmlns="urn:schemas-microsoft-com:office:spreadsheet" '
    + 'xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet">'
    + '<Styles><Style ss:ID="h"><Font ss:Bold="1"/></Style></Styles>'
    + '<Worksheet ss:Name="Sheet1"><Table>';
  xml += "<Row>" + headers.map(function(h){
    return '<Cell ss:StyleID="h"><Data ss:Type="String">' + _xlsEsc(h) + "</Data></Cell>";
  }).join("") + "</Row>";
  rows.forEach(function(r){
    xml += "<Row>" + r.map(function(c){
      var num = Number(c);
      var isNum = (c !== "" && c != null && !isNaN(num) && isFinite(num));
      return '<Cell><Data ss:Type="' + (isNum ? "Number" : "String") + '">'
        + _xlsEsc(isNum ? num : c) + "</Data></Cell>";
    }).join("") + "</Row>";
  });
  xml += "</Table></Worksheet></Workbook>";
  var blob = new Blob([xml], { type: "application/vnd.ms-excel;charset=utf-8" });
  var a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  a.click();
  URL.revokeObjectURL(a.href);
}

async function lossExportExcel(){
  var btn = $("btn-loss-export");
  if(!btn || btn.disabled) return;
  btn.disabled = true;
  var EXPORT_MAX = 10000, PAGE_SIZE = 100;
  try{
    var rows = [], page = 1, total = 0;
    while(page <= EXPORT_MAX / PAGE_SIZE){
      var data = await api("GET", STAT_API + "/loss-detail?page=" + page
        + "&page_size=" + PAGE_SIZE + _lossDetailQuery());
      total = data.total || 0;
      (data.items || []).forEach(function(r){
        rows.push([
          r.customer_name || "未命名客户",
          r.external_userid,
          r.member_name || r.member_userid,
          r.store_name || "",
          r.loss_type || "",
          r.match_detail || "",
          fmtTime(r.loss_date),
          r.follow_state || "",
          fmtTime(r.add_time)
        ]);
      });
      if(page * PAGE_SIZE >= total || !(data.items || []).length) break;
      page++;
    }
    if(!rows.length){ showMsg("当前筛选无数据可导出", "error"); return; }
    var headers = ["客户", "external_userid", "跟进成员", "所属门店", "流失类型", "判定依据", "流失日期", "跟进状态", "添加时间"];
    var d1 = $("stat-loss-start").value, d2 = $("stat-loss-end").value;
    var tag = (d1 && d2) ? d1 + "~" + d2 : (d1 || d2 ? (d1 || d2) : "全部");
    downloadXls(headers, rows, "客户流失明细_" + tag + ".xls");
    showMsg("已导出 " + rows.length + " 条（共 " + total + " 条"
      + (total > rows.length ? "，超出 1 万行已截断，请缩小筛选范围" : "") + "）", "success");
  }catch(e){
    showMsg("导出失败：" + e.message, "error");
  }finally{
    btn.disabled = false;
  }
}
$("btn-loss-export").onclick = function(){ lossExportExcel(); };

/* ==================== P1 轻量操作预警（/api/v1/wecom/oper-log/alerts + /alert-rules） ====================
   独立页「数据统计 → 操作预警」（权限 wecom:alertcenter:read 查看 / wecom:alertcenter:manage 处理）。
   数据源与操作日志页预警区块同表（wecom_oper_log_alert），本页新增：
   ① 概览卡（未处理/高级别未处理/已处理）② 阈值只读展示（env 来源）
   ③ 标记已处理/退回（PATCH /alerts/{id}）。区间固定近 7 天截至昨日（接口默认）。 */
var OPERALERT_API = "/api/v1/wecom/oper-log";
var oaState = { page: 1, pages: 1, total: 0 };

function canOperAlertManage(){ return !!(ME && ME.perms && ME.perms.indexOf("wecom:alertcenter:manage") >= 0); }
function operRuleLabel2(code){
  /* 与 operRuleLabel 同源（2026-12-04 契约 4 条规则）；两份函数并存是历史遗留，
     新增规则时两处都要改，或直接合并为一份。 */
  if(code === "R_DEL_MEMBER") return "删除客户·单员工>10";
  if(code === "R_DEL_COMPANY") return "删除客户·全司>50";
  if(code === "R_NEW_DEVICE") return "新设备登录·单员工>3";
  if(code === "R_DEVICE_LOCK") return "锁定设备·全司>10人";
  return "规则 " + code;
}

async function loadOperAlertCenter(){
  loadOaThresholds();
  loadOaStats();
  loadOaAlerts();
  loadOaMonthOptions();
  loadOaStoreOptions();
}

/* 月份下拉：从预警数据已有 oper_date 去重取月份（有数据才可选，避免空查） */
async function loadOaMonthOptions(){
  try{
    var data = await api("GET", OPERALERT_API + "/alerts?page=1&page_size=1&start=2000-01-01");
    /* 用宽区间拿不到全部月份，这里改为后端无月份接口下取近 180 天兜底：改为直接取告警表 distinct 月份需新端点，
       简化：月份选项由本地静态近 12 个月生成（预警最多回溯 180 天） */
    var sel = $("oa-month");
    var cur = sel.value;
    var opts = '<option value="">全部月份</option>';
    var now = new Date();
    for(var i = 11; i >= 0; i--){
      var d = new Date(now.getFullYear(), now.getMonth() - i, 1);
      var y = d.getFullYear(), m = String(d.getMonth() + 1).padStart(2, "0");
      opts += '<option value="' + y + '-' + m + '">' + y + '-' + m + '</option>';
    }
    sel.innerHTML = opts;
    if(cur && sel.querySelector('option[value="' + cur + '"]')) sel.value = cur;
  }catch(e){ /* 月份下拉失败不阻断 */ }
}

/* 门店下拉：操作日志域专用 /store-options（scope 感知，权限=alertcenter/operlog:read） */
async function loadOaStoreOptions(){
  try{
    var data = await api("GET", OPERALERT_API + "/store-options");
    var sel = $("oa-store");
    var cur = sel.value;
    sel.innerHTML = '<option value="">全部门店</option>' + (data.items || []).map(function(s){
      return '<option value="' + esc(s.dept_id) + '">' + esc(s.name) + '</option>';
    }).join("");
    if(cur && sel.querySelector('option[value="' + cur + '"]')) sel.value = cur;
  }catch(e){ /* 门店下拉失败不阻断 */ }
}

async function loadOaThresholds(){
  try{
    var data = await api("GET", OPERALERT_API + "/alert-rules");
    /* 2026-12-04：后端返回契约 4 条新规则（rule_code/rule_key/name/level/compare/
       threshold/caliber），前端通用渲染，不再硬编码 R2/R3 两条。 */
    var rules = data.rules || [];
    var html = "当前生效阈值：";
    if(rules.length){
      html += rules.map(function(r){
        var lv = r.level === "high" ? "高" : (r.level === "mid" ? "中" : "低");
        return "<b>" + esc(r.name || r.rule_code) + "</b> "
          + esc(r.compare || ">") + " " + esc(r.threshold) + "（" + lv + "）";
      }).join(" · ");
    }else{
      html += "—";
    }
    if(data.adjust_hint) html += "<br>" + esc(data.adjust_hint);
    $("oa-threshold-info").innerHTML = '<svg class="ico"><use href="#i-info"/></svg>' + html;
  }catch(e){
    $("oa-threshold-info").innerHTML = '<svg class="ico"><use href="#i-info"/></svg>阈值信息加载失败：' + esc(e.message);
  }
}

async function loadOaStats(){
  var base = OPERALERT_API + "/alerts?page=1&page_size=1";
  try{
    var p = await api("GET", base + "&status=pending");
    var h = await api("GET", base + "&status=pending&level=high");
    var d = await api("GET", base + "&status=done");
    var nums = $("oa-kpis").querySelectorAll(".kpi-num");
    if(nums.length === 3){
      nums[0].textContent = fmtNum(p.total || 0);
      nums[1].textContent = fmtNum(h.total || 0);
      nums[2].textContent = fmtNum(d.total || 0);
    }
  }catch(e){ /* 概览失败不阻断列表 */ }
}

async function loadOaAlerts(){
  /* 空值不传参：空串会触发后端 pattern 422（同 loadOperAlerts 修复口径） */
  var st = $("oa-status").value || "", lv = $("oa-level").value || "";
  var mo = $("oa-month") ? $("oa-month").value || "" : "";
  var so = $("oa-store") ? $("oa-store").value || "" : "";
  var url = OPERALERT_API + "/alerts?page=" + oaState.page + "&page_size=10"
    + (st ? "&status=" + st : "") + (lv ? "&level=" + lv : "")
    + (mo ? "&month=" + encodeURIComponent(mo) : "")
    + (so ? "&store_dept_id=" + encodeURIComponent(so) : "");
  try{
    var data = await api("GET", url);
    oaState.total = data.total || 0;
    oaState.pages = Math.max(1, Math.ceil(oaState.total / 10));
    if(oaState.page > oaState.pages){ oaState.page = oaState.pages; return loadOaAlerts(); }
    $("oa-total").textContent = "共 " + oaState.total + " 条";
    $("oa-cur-page").textContent = oaState.page + " / " + oaState.pages;
    $("oa-prev").disabled = oaState.page <= 1;
    $("oa-next").disabled = oaState.page >= oaState.pages;
    var tb = $("tb-oa");
    if(!(data.items || []).length){
      tb.innerHTML = '<tr><td colspan="8"><div class="empty">该区间暂无预警</div></td></tr>';
      return;
    }
    tb.innerHTML = data.items.map(function(a, i){
      var levelTag = a.level === "high" ? '<span class="tag danger">高</span>' : '<span class="tag warning">中</span>'; /* 3.4：P2 警告用 warning，不再用灰 */
      var statusTag = alertDispTag(operDispSt(a.status), a.handled_by, a.handled_at); /* V1.05 四态 */
      var member = a.userid === "__company__" ? '<span class="cell-main">全公司</span>'
        : '<span class="cell-main">' + esc(a.member_name || a.userid)
          + (a.member_name ? '<span class="cell-sub" style="margin:0 0 0 2px">' + esc(a.userid) + '</span>' : '') + '</span>';
      /* V1.05：四态处置走共用弹层（wecom:alert:handle 或 alertcenter:manage） */
      var act = alertDispOps(operDispSt(a.status), "wecom:alertcenter:manage", ["claim", "resolve", "ignore", "reset"], i);
      return "<tr>"
        + "<td>" + esc(a.oper_date) + "</td>"
        + "<td>" + esc(a.rule_code) + '<span class="cell-sub" style="margin:0 0 0 2px">' + esc(operRuleLabel2(a.rule_code)) + '</span></td>'
        + "<td>" + member + "</td>"
        + "<td>" + esc(a.dept_names || "—") + "</td>"
        + "<td>" + levelTag + "</td>"
        + '<td style="max-width:260px;word-break:break-all">' + esc(_operAlertDetailText(a.detail)) + "</td>"
        + "<td>" + statusTag + "</td>"
        + "<td>" + act + "</td>"
        + "</tr>";
    }).join("");
    bindDispButtons(tb, "oper", data.items, function(a){
      return operRuleLabel2(a.rule_code) + "｜" + a.oper_date + "｜" + (a.userid === "__company__" ? "全公司" : (a.member_name || a.userid || "—"));
    }, function(){ loadOaAlerts(); loadOaStats(); });
  }catch(e){
    $("tb-oa").innerHTML = '<tr><td colspan="8"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

/* V1.05：operAlertSetStatus 已由共用处置弹层（openAlertDisp）替代 */

function oaSearch(){ oaState.page = 1; loadOaAlerts(); }
$("btn-oa-search").onclick = function(){ oaSearch(); };
$("btn-oa-reset").onclick = function(){ $("oa-status").value = ""; $("oa-level").value = ""; if($("oa-month")) $("oa-month").value = ""; if($("oa-store")) $("oa-store").value = ""; oaSearch(); };
$("btn-oa-refresh").onclick = function(){ loadOaThresholds(); loadOaStats(); loadOaAlerts(); };
$("oa-status").onchange = function(){ oaSearch(); };
$("oa-level").onchange = function(){ oaSearch(); };
if($("oa-month")) $("oa-month").onchange = function(){ oaSearch(); };
if($("oa-store")) $("oa-store").onchange = function(){ oaSearch(); };
$("oa-prev").onclick = function(){ if(oaState.page > 1){ oaState.page--; loadOaAlerts(); } };
$("oa-next").onclick = function(){ if(oaState.page < oaState.pages){ oaState.page++; loadOaAlerts(); } };

/* ---------- 报表订阅（V1.2-3 FR-REPORT-001：/reports/subscriptions CRUD+测试发送） ---------- */
var repPage = 1;
var repEditId = null;   // null=新建；数字=编辑

function renderReports(items, total){
  $("tb-reports").innerHTML = items.length ? items.map(function(it){
    var stCls = it.enabled ? "good" : "flat";
    var runCls = it.last_run_status === "success" ? "good" : (it.last_run_status === "failed" ? "bad" : "flat");
    var runTxt = it.last_run_status === "success" ? "成功" : (it.last_run_status === "failed" ? "失败" : "未发送");
    var typeTxt = it.report_type === "daily_kpi" ? "T-1 全司 KPI 日报" : esc(it.report_type);
    var cycTxt = it.schedule_type === "daily" ? "每日" : "每周一";
    return "<tr>"
      + "<td>" + esc(it.name) + "</td>"
      + "<td>" + typeTxt + "</td>"
      + "<td>" + cycTxt + "</td>"
      + "<td class='num'>" + esc(it.schedule_time) + "</td>"
      + "<td title=\"" + esc(it.recipients.join("; ")) + "\">" + esc(it.recipients.join("; ")) + "</td>"
      + "<td><span class='mom " + stCls + "'>" + (it.enabled ? "启用" : "停用") + "</span></td>"
      + "<td><span class='mom " + runCls + "'>" + runTxt + (it.last_run_time ? " · " + String(it.last_run_time).slice(0, 16).replace("T", " ") : "") + "</span></td>"
      + "<td class='cell-sub'>" + esc(it.last_run_msg || "—") + "</td>"
      + "<td>"
      + "<button class='btn btn-sm' onclick='editSubscription(" + it.id + ")'>编辑</button> "
      + "<button class='btn btn-sm' onclick='toggleSubscription(" + it.id + ", " + (it.enabled ? 0 : 1) + ")'>" + (it.enabled ? "停用" : "启用") + "</button> "
      + "<button class='btn btn-sm' onclick='sendTestReport(" + it.id + ")'>测试发送</button> "
      + "<button class='btn btn-sm btn-danger' onclick='deleteReport(" + it.id + ", \"" + esc(it.name) + "\")'>删除</button>"
      + "</td></tr>";
  }).join("") : '<tr><td colspan="9"><div class="empty">暂无订阅，点击「新建订阅」创建</div></td></tr>';
}

async function loadReports(){
  $("tb-reports").innerHTML = '<tr><td colspan="9"><div class="empty">加载中…</div></td></tr>';
  try{
    var data = await api("GET", REPORT_API + "/subscriptions?page=" + repPage + "&page_size=20");
    renderReports(data.items || [], data.total || 0);
  }catch(e){
    $("tb-reports").innerHTML = '<tr><td colspan="9"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

function openSubEdit(id, it){
  repEditId = id;
  $("subedit-title").textContent = id ? "编辑订阅" : "新建订阅";
  if(id && it){
    $("subedit-name").value = it.name;
    $("subedit-type").value = it.schedule_type;
    var hh = String(it.schedule_time).split(":");
    $("subedit-hour").value = hh[0]; $("subedit-minute").value = hh[1];
    $("subedit-rcpt").value = it.recipients.join("; ");
    $("subedit-enabled").value = it.enabled ? "1" : "0";
  }else{
    $("subedit-name").value = ""; $("subedit-type").value = "daily";
    $("subedit-hour").value = "9"; $("subedit-minute").value = "0";
    $("subedit-rcpt").value = ""; $("subedit-enabled").value = "1";
  }
  openModal("m-subedit");
}

$("btn-rep-new").onclick = function(){ openSubEdit(null, null); };
$("btn-rep-refresh").onclick = function(){ loadReports(); };
$("btn-subedit-save").onclick = async function(){
  var name = $("subedit-name").value.trim();
  var rcpt = $("subedit-rcpt").value.trim();
  var h = parseInt($("subedit-hour").value, 10), m = parseInt($("subedit-minute").value, 10);
  if(!name){ showMsg("请填写订阅名称", "error"); return; }
  if(!rcpt){ showMsg("请填写收件邮箱", "error"); return; }
  if(isNaN(h) || isNaN(m) || h < 0 || h > 23 || m < 0 || m > 59){ showMsg("发送时刻不合法（时 0-23 / 分 0-59）", "error"); return; }
  var body = {
    name: name, report_type: "daily_kpi",
    schedule_type: $("subedit-type").value,
    schedule_hour: h, schedule_minute: m,
    recipients: rcpt, enabled: $("subedit-enabled").value === "1"
  };
  try{
    if(repEditId){
      await api("PUT", REPORT_API + "/subscriptions/" + repEditId, body);
      showMsg("订阅已更新", "ok");
    }else{
      await api("POST", REPORT_API + "/subscriptions", body);
      showMsg("订阅已创建", "ok");
    }
    closeModal("m-subedit");
    loadReports();
  }catch(e){ showMsg(e.message, "error"); }
};

async function editSubscription(id){
  try{
    var data = await api("GET", REPORT_API + "/subscriptions?page=1&page_size=100");
    var it = null;
    (data.items || []).forEach(function(x){ if(x.id === id) it = x; });
    if(!it){ showMsg("订阅不存在或已删除", "error"); return; }
    openSubEdit(id, it);
  }catch(e){ showMsg(e.message, "error"); }
}

async function toggleSubscription(id, enable){
  try{
    var data = await api("GET", REPORT_API + "/subscriptions?page=1&page_size=100");
    var it = null;
    (data.items || []).forEach(function(x){ if(x.id === id) it = x; });
    if(!it){ showMsg("订阅不存在或已删除", "error"); return; }
    await api("PUT", REPORT_API + "/subscriptions/" + id, {
      name: it.name, report_type: it.report_type, schedule_type: it.schedule_type,
      schedule_hour: parseInt(String(it.schedule_time).split(":")[0], 10),
      schedule_minute: parseInt(String(it.schedule_time).split(":")[1], 10),
      recipients: it.recipients.join("; "), enabled: !!enable
    });
    showMsg(enable ? "已启用" : "已停用", "ok");
    loadReports();
  }catch(e){ showMsg(e.message, "error"); }
}

async function sendTestReport(id){
  try{
    var r = await api("POST", REPORT_API + "/subscriptions/" + id + "/send-test");
    showMsg(r.message || (r.success ? "已发送" : "发送失败"), r.success ? "ok" : "error");
    loadReports();
  }catch(e){ showMsg(e.message, "error"); }
}

async function deleteReport(id, name){
  if(!confirm("确认删除订阅「" + name + "」？删除后不再发送报表。")) return;
  try{
    await api("DELETE", REPORT_API + "/subscriptions/" + id);
    showMsg("订阅已删除", "ok");
    loadReports();
  }catch(e){ showMsg(e.message, "error"); }
}

/* ==================== 指标口径说明（feat/metric-help） ==================== */
/* 口径来源：企微原生指标以企业微信官方开发文档为准（o 字段逐字摘录官方定义，u 为官方文档链接）；
   本系统派生指标（r:"local"）以本地实现为准。核对日期：2026-12-02。
   key = 页面显示文本（去首尾空白、去排序箭头）；同名异义按优先级用 "页面id|文本" > "kpi:文本"（KPI 卡）
         / "th:文本"（表头）> 通用键 覆盖；任意元素可用 data-mk="键" 显式指定。
   字段：t=标题  o=企业微信官方定义（原文）  u=官方文档链接  d=本系统口径
         s=数据来源与出数时间  w=统计窗口  n=使用提示（缺省不显示该段） */
var DOC_BEHAVIOR = "https://developer.work.weixin.qq.com/document/path/92132";        // 获取「联系客户统计」数据
var DOC_BEHAVIOR_FAQ = "https://open.work.weixin.qq.com/help2/pc/14234";                 // 联系客户统计常见问题
var DOC_GROUP = "https://developer.work.weixin.qq.com/document/path/96359";              // 获取「群聊数据统计」数据
var DOC_MOMENT = "https://developer.work.weixin.qq.com/document/path/93333";             // 获取客户朋友圈全部的发表记录
var DOC_TAG = "https://developer.work.weixin.qq.com/document/path/92117";                // 管理企业标签
var DOC_MARK_TAG = "https://developer.work.weixin.qq.com/document/path/92118";           // 编辑客户企业标签
var DOC_TRANSFER_CUST = "https://developer.work.weixin.qq.com/document/27272";            // 分配离职成员的客户
var DOC_TRANSFER_GROUP = "https://developer.work.weixin.qq.com/document/path/93242";      // 分配离职成员的客户群
var DOC_TRANSFER_HELP = "https://work.weixin.qq.com/help?doc_id=13210&person_id=1";       // 如何使用离职继承分配成员的客户
var DOC_OPER_LOG = "https://developer.work.weixin.qq.com/document/path/100178";          // 获取成员操作记录

var METRIC_SRC_STAT = "企业微信「联系客户统计」接口，按成员 × 日粒度落库。官方每晚 12:00 更新一次（一般 23:50 左右出数），更新后当日数据不再改变；因此本系统按 T-1 口径取数，今天的数据要到明天才有。";
var METRIC_SRC_SCOPE = "只统计你数据权限可见的成员 / 门店。门店归属 = 成员沿部门树上溯最近的「门店」节点；未归属门店的成员计入全司，但不计入任何门店。";
var METRIC_SRC_GROUP = "企业微信「群聊数据统计」接口，按群主 × 日粒度落库，次日出数（T-1 口径）；企业微信仅保留最近 180 天数据。";
var METRIC_MOM = "环比 =（本期 ÷ 上期 − 1）× 100%。上期为 0 时无法计算，显示「—」。";

var METRIC_DOCS = {
  /* ---------- 首页（每日 06:00 固化的全司 KPI 快照） ---------- */
  "去重客户数": { t: "去重客户数",
    d: "当前有效跟进关系中，按客户去重后的客户数量。同一客户无论被几位成员添加，都只算 1 个。",
    s: "每日 06:00 固化的 KPI 快照（全司口径），页面显示的是最近一次快照日（昨日）的数值。",
    n: "与「跟进关系数」的差距来自「一个客户被多个成员添加」，属正常现象，不是数据错误。" },
  "跟进关系数": { t: "跟进关系数",
    d: "有效跟进关系的条数 = 客户 × 跟进成员。同一客户被多个成员添加计多条，与企业微信「联系客户统计」按关系链计算的口径一致；已解除的关系不计。",
    s: "每日 06:00 固化的 KPI 快照（全司口径）。" },
  "去重客户群数": { t: "去重客户群数",
    d: "当前状态有效的客户群数量，按群 ID 去重。",
    s: "每日 06:00 固化的 KPI 快照（全司口径）。" },
  "已覆盖成员数": { t: "已覆盖成员数",
    d: "至少拥有 1 条有效跟进关系的成员数（按成员去重）。",
    s: "每日 06:00 固化的 KPI 快照（全司口径）。" },
  "当日流失数": { t: "当日流失数",
    d: "客户删除 / 拉黑成员的次数合计。",
    s: "每日 06:00 固化的 KPI 快照（全司口径）。",
    n: "这里的「当日」指快照统计日（即昨日），不是今天。" },

  /* ---------- 运营看板 KPI（统计看板首页签；本地实时口径，受可见域约束） ---------- */
  "客户数（去重）": { t: "客户数（去重）",
    d: "可见成员的有效跟进关系中，按客户去重的客户数。同一客户只算 1 个。",
    s: "本地跟进关系表实时计算，随同步刷新（非快照）。" + METRIC_SRC_SCOPE },
  "kpi:跟进关系数": { t: "跟进关系数",
    d: "可见成员的有效跟进关系条数 = 客户 × 跟进成员，同一客户被多人添加计多条（关系链口径，与企业微信统计一致）。",
    s: "本地跟进关系表实时计算，随同步刷新（非快照）。" + METRIC_SRC_SCOPE },
  "kpi:今日新增": { t: "今日新增",
    d: "今天（自然日 0 点起）新增的有效跟进关系数（关系链口径，同一客户被多个成员添加计多条），仅统计主动添加（add_way∈1..16）。",
    s: "本地口径：读取同步落库的添加时间与添加来源，由客户增量同步（10:00 起每 4 小时）刷新。" + METRIC_SRC_SCOPE,
    n: "离职/在职交接与管理员分配（add_way=201/202）不计入——企微会把「客户换归属」重置为新增且官方无法剔除，2026-12-04 起全站新增口径统一排除；一天内数值会随同步持续增长。" },
  "昨日流失（删除/拉黑）": { t: "昨日流失（删除 / 拉黑）",
    o: "negative_feedback_cnt：删除/拉黑成员的客户数，即将成员删除或加入黑名单的客户数。",
    u: DOC_BEHAVIOR,
    d: "昨日企业微信「删除/拉黑成员的客户数」合计。注意方向：是客户把成员删除或拉黑。",
    s: METRIC_SRC_STAT + METRIC_SRC_SCOPE },
  "累计流失（全期）": { t: "累计流失（全期）",
    o: "negative_feedback_cnt：删除/拉黑成员的客户数。",
    u: DOC_BEHAVIOR,
    d: "本地落库以来全部日期的「删除/拉黑成员的客户数」合计，不设日期边界。",
    s: METRIC_SRC_STAT + METRIC_SRC_SCOPE },

  /* ---------- 客户群概览 KPI（群统计，区间） ---------- */
  "客户群总数（期末）": { t: "客户群总数（期末）",
    o: "chat_total：截至当天客户群总数量。",
    u: DOC_GROUP,
    d: "取统计区间最后一日的「客户群总数量」合计（期末快照，不做逐日累加）。",
    s: METRIC_SRC_GROUP },
  "新增群数": { t: "新增群数",
    o: "new_chat_cnt：新增客户群数量。",
    u: DOC_GROUP,
    d: "统计区间内每日「新增客户群数量」合计。",
    s: METRIC_SRC_GROUP },
  "新增群人数": { t: "新增群人数",
    o: "new_member_cnt：客户群新增群人数。",
    u: DOC_GROUP,
    d: "统计区间内每日「客户群新增群人数」合计。",
    s: METRIC_SRC_GROUP },
  "群消息总数": { t: "群消息总数",
    o: "msg_total：截至当天客户群消息总数。",
    u: DOC_GROUP,
    d: "统计区间内各日客户群消息数相加，即区间内的群消息总量。",
    s: METRIC_SRC_GROUP,
    n: "企业微信官方文档措辞为「截至当天客户群消息总数」，但接口实际按日返回当日的消息数（已用线上数据逐日核验，数值随日升降）；本系统按日相加即区间总量，不存在重复累计。" },
  "活跃群数（日均）": { t: "活跃群数（日均）",
    o: "chat_has_msg：截至当天有发过消息的客户群数量。",
    u: DOC_GROUP,
    d: "统计区间内各日「有发过消息的客户群数量」的日平均值，即平均每天有多少个群有消息。",
    s: METRIC_SRC_GROUP,
    n: "企业微信官方文档措辞为「截至当天有发过消息的客户群数量」，但接口实际按日返回当日有消息的群数（已用线上数据逐日核验），不是历史累计。" },

  /* ---------- 数据质量监控 ---------- */
  "客户归属率": { t: "客户归属率",
    d: "已归属客户数 ÷ 有效客户总数 × 100%。客户在跟进关系表中有有效关系即视为已归属；基数为未删除的客户。",
    s: "本地客户表 + 跟进关系表实时计算。" },
  "快照覆盖率": { t: "快照覆盖率",
    d: "已固化 KPI 快照的天数 ÷ 期望天数 × 100%。期望区间 = 最早固化日 ~ 昨日（快照每日 06:00 固化昨日数据，当日不在期望内）。",
    s: "KPI 快照表。" },
  "近 7 天任务成功率": { t: "近 7 天任务成功率",
    d: "近 7 天内结束的同步任务中，成功任务所占比例 × 100%。部分失败（partial）的任务不计为成功。",
    s: "同步任务表。" },
  "关键字段最高缺失率": { t: "关键字段最高缺失率",
    d: "客户昵称 / 企微备注 / 标签三项关键字段中，缺失率最高的一项的缺失率。",
    s: "本地客户表 + 跟进关系表实时计算。",
    n: "字段清单为初版三项占位，后续可能增补。" },
  "近 7 天成功 / 运行 / 失败": { t: "近 7 天成功 / 运行 / 失败",
    d: "近 7 天内结束的同步任务次数：成功 / 全部 / 失败（含部分失败）。",
    s: "同步任务表。" },
  "近 7 天成功率": { t: "近 7 天成功率",
    d: "近 7 天内成功的同步任务次数 ÷ 全部任务次数 × 100%。部分失败不计为成功。" },
  "统计基数": { t: "统计基数",
    d: "缺失率计算时的分母。昵称缺失以「有效客户」为基数；企微备注缺失、标签缺失以「有效跟进关系」为基数。" },
  "缺失率": { t: "缺失率",
    d: "该字段为空（或空数组）的记录数 ÷ 统计基数 × 100%。" },
  "字段缺失行数": { t: "字段缺失行数",
    d: "该字段为空的记录数。分母见「统计基数」。" },

  /* ---------- 同步任务 ---------- */
  "成功 / 失败 / 总数": { t: "成功 / 失败 / 总数",
    d: "任务的处理计数：成功数 / 失败数 / 总数。不同任务类型的计数单位不同（按分片或按行），以任务详情为准。" },
  "尝试次数": { t: "尝试次数",
    d: "该分片已执行的同步尝试次数；失败后重跑会累加。" },
  /* ---------- 统计看板：成员行为类指标（成员排行 / 流失榜 / 门店横比 / 运营看板） ---------- */
  "新增客户": { t: "新增客户",
    o: "本地口径（2026-12-04 起）：跟进关系表中成员主动添加的客户数，仅 add_way∈1..16（扫描/搜索/名片/群聊/通讯录/微信好友/视频号/会议/客服等）。官方 new_contact_cnt 因混入继承/分配且无法剔除，已不再用于展示。",
    u: DOC_BEHAVIOR,
    d: "按成员 × 日的新增客户数合计（本地跟进关系表，关系链口径）：仅统计主动添加（add_way∈1..16），离职/在职交接与管理员分配（add_way=201/202）不计入。",
    s: "本地跟进关系表实时聚合（官方 92132 new_contact_cnt 会把继承/分配计入且无法剔除，2026-12-04 起改用本地口径）。" + METRIC_SRC_SCOPE,
    w: "单日模式 = 当日值；区间模式 = 区间内逐日相加。",
    n: "客户从 A 员工交接到 B 员工（继承/分配）时，B 名下关系的添加时间会被企微重置为交接日且来源变为 202——这类「换归属」不算新增；当天添加、当天即解除的关系仍计入（与官方口径一致，不按当前关系状态过滤）。" },
  "删除/拉黑": { t: "删除 / 拉黑",
    o: "negative_feedback_cnt：删除/拉黑成员的客户数，即将成员删除或加入黑名单的客户数。",
    u: DOC_BEHAVIOR,
    d: "按成员 × 日的「删除/拉黑成员的客户数」合计。注意方向：是客户把成员删除或拉黑，不是成员删除客户。",
    s: METRIC_SRC_STAT + METRIC_SRC_SCOPE,
    n: "成员主动删除客户不计入该指标；成员删除客户当天的行为数据官方也不统计。" },
  "聊天总数": { t: "聊天总数",
    o: "chat_cnt：聊天总数，成员有主动发送过消息的单聊总数。",
    u: DOC_BEHAVIOR,
    d: "按成员 × 日的「聊天总数」合计：成员有主动发送过消息的单聊数（不含群聊）。",
    s: METRIC_SRC_STAT + METRIC_SRC_SCOPE },
  "消息总数": { t: "消息总数",
    o: "message_cnt：发送消息数，成员在单聊中发送的消息总数。",
    u: DOC_BEHAVIOR,
    d: "按成员 × 日的「发送消息数」合计（单聊，不含群聊）；群主排行 / 运营看板群指标中为企业微信「群聊数据统计」的 msg_total。",
    s: METRIC_SRC_STAT + METRIC_SRC_SCOPE,
    n: "企业群发、个人群发、自动回复、已删除 / 撤回的消息都会被计入；欢迎语、打招呼内容不计入。" },
  "回复率": { t: "回复率",
    o: "reply_percentage：已回复聊天占比，浮点型，客户主动发起聊天后，成员在一个自然日内有回复过消息的聊天数/客户主动发起的聊天数比例，不包括群聊，仅在确有聊天时返回。",
    u: DOC_BEHAVIOR,
    d: "即企业微信的「已回复聊天占比」。",
    s: METRIC_SRC_STAT + METRIC_SRC_SCOPE,
    n: "企业微信只定义了单日公式，未定义多天如何聚合，接口也不返回分子分母，无法精确加权。本系统成员排行 / 门店横比中的区间回复率是「成员日」数值的简单平均（每个有聊天的成员日权重相同），与企业微信管理后台的多天数据可能有差异。成员主动发起的会话不计入分母。" },
  "平均回复时长": { t: "平均回复时长",
    o: "avg_reply_time：平均首次回复时长，单位为分钟，即客户主动发起聊天后，成员在一个自然日内首次回复的时长间隔为首次回复时长，所有聊天的首次回复总时长/已回复的聊天总数即为平均首次回复时长，不包括群聊，仅在确有聊天时返回。",
    u: DOC_BEHAVIOR,
    d: "即企业微信的「平均首次回复时长」，单位：分钟。",
    s: METRIC_SRC_STAT + METRIC_SRC_SCOPE,
    n: "企业微信只定义了单日公式，未定义多天如何聚合，接口也不返回分子分母，无法精确加权。本系统成员排行中的区间值是「成员日」数值的简单平均，可能与企业微信管理后台有差异；无聊天记录的成员显示「—」。" },
  "净增": { t: "净增",
    d: "新增客户 − 窗口流失。新增为本地口径（仅主动添加，交接/分配不计），流失为官方口径（客户删除/拉黑）。",
    s: "新增=本地跟进关系表实时聚合；流失=" + METRIC_SRC_STAT + METRIC_SRC_SCOPE,
    w: "与页面所选统计窗口一致。" },
  "窗口流失": { t: "窗口流失",
    d: "统计窗口内的删除 / 拉黑次数合计。",
    s: METRIC_SRC_STAT + METRIC_SRC_SCOPE,
    w: "与页面所选统计窗口一致。" },
  "累计流失": { t: "累计流失",
    d: "本地落库以来全部日期的删除 / 拉黑次数合计，不设日期边界。",
    s: METRIC_SRC_STAT + METRIC_SRC_SCOPE },
  "新增环比": { t: "新增环比",
    d: "新增客户数的环比。" + METRIC_MOM,
    s: "新增为本地跟进关系表实时聚合（2026-12-04 起本地口径），环比随之计算。",
    w: "本期 = 当前统计窗口，上期 = 紧邻的上一等长窗口。" },
  "流失环比": { t: "流失环比",
    d: "窗口流失的环比。" + METRIC_MOM,
    s: METRIC_SRC_STAT,
    w: "本期 = 当前统计窗口，上期 = 紧邻的上一等长窗口。" },
  "排名": { t: "排名",
    d: "按当前排序指标降序排列的名次；切换排序指标后排名随之变化。" },
  "送达人次": { t: "送达人次",
    o: "get_moment_send_result「获取客户朋友圈发表后的可见客户列表」：发表后，可在微信朋友圈中查看的客户列表。",
    u: DOC_MOMENT,
    d: "朋友圈发表后实际可在微信朋友圈查看的客户人次合计（按成员 × 朋友圈明细计数）。",
    s: "朋友圈门店日报表（按门店 × 任务日聚合），次日出数。",
    w: "与页面所选统计窗口一致。",
    n: "企业微信接口不返回已删除的朋友圈；可见范围类数据企业微信仅保留约 30 天。" },
  "送达率": { t: "送达率",
    u: DOC_MOMENT,
    d: "送达人次 ÷ 可见人次 × 100%，即「实际发表后可查看」占「创建时选择的可见范围」的比例；可见人次为 0 时不计算，显示「—」。",
    s: "朋友圈门店日报表。",
    n: "门店日报中送达率低于警戒线（默认 70%）且有企业发表、有可见时会触发「送达率偏低」预警。" },

  /* ---------- 统计看板：群主排行 / 运营看板群指标 ---------- */
  "群总数": { t: "群总数",
    o: "chat_total：截至当天客户群总数量。",
    u: DOC_GROUP,
    d: "统计区间最后一日，该群主名下的客户群数量。",
    s: METRIC_SRC_GROUP },
  "活跃群": { t: "活跃群",
    o: "chat_has_msg：截至当天有发过消息的客户群数量。",
    u: DOC_GROUP,
    d: "统计区间内该群主各日「有发过消息的客户群数量」的最大值（区间内单日峰值）。",
    s: METRIC_SRC_GROUP,
    n: "接口按日返回当日有消息的群数，不是历史累计；区间取最大值而非期末值或日均。" },
  "客户关系总数": { t: "客户关系总数",
    d: "有效跟进关系条数 = 客户 × 跟进成员（同「跟进关系数」）。",
    s: "区间最后一日的存量快照。" + METRIC_SRC_SCOPE },
  "纯客户数": { t: "纯客户数",
    d: "按客户去重的客户数（同「客户数（去重）」）。",
    s: "区间最后一日的存量快照。" + METRIC_SRC_SCOPE },
  "群消息数": { t: "群消息数",
    o: "msg_total：截至当天客户群消息总数。",
    u: DOC_GROUP,
    d: "统计区间内各日客户群消息数相加，即区间内的群消息总量。",
    s: METRIC_SRC_GROUP,
    n: "企业微信官方文档措辞为「截至当天客户群消息总数」，但接口实际按日返回当日消息数（已用线上数据逐日核验），逐日相加即区间总量，不存在重复累计。" },
  "客户群总数": { t: "客户群总数",
    o: "chat_total：截至当天客户群总数量。",
    u: DOC_GROUP,
    d: "区间最后一日的客户群数量合计（期末快照）。",
    s: METRIC_SRC_GROUP },
  "有消息群": { t: "有消息群",
    o: "chat_has_msg：截至当天有发过消息的客户群数量。",
    u: DOC_GROUP,
    d: "区间期末当日「有发过消息的客户群」的数量合计（当日值，不是历史累计）。",
    s: METRIC_SRC_GROUP,
    n: "接口按日返回当日有消息的群数；区间模式取期末最后一天的值，单日模式即当日值。" },
  "群总人数": { t: "群总人数",
    o: "member_total：截至当天客户群总人数。",
    u: DOC_GROUP,
    d: "区间最后一日各客户群成员数合计（期末快照）。",
    s: METRIC_SRC_GROUP,
    n: "企业微信官方口径不去重：同一客户在多个群里会被重复计算。" },
  "活跃成员数": { t: "活跃成员数",
    d: "区间内「有聊天的成员日」次数合计：某成员某天有聊天即计 1，按成员 × 日累加。",
    s: METRIC_SRC_STAT + METRIC_SRC_SCOPE,
    n: "这是成员 × 日的计数，不是去重人数：同一成员连续 7 天有聊天会计 7。" },
  "平均回复率": { t: "平均回复率",
    d: "区间内成员日回复率的简单平均值（未按会话量加权）。",
    s: METRIC_SRC_STAT + METRIC_SRC_SCOPE,
    n: "企业微信只定义了单日公式，未定义多天如何聚合，接口也不返回分子分母，无法精确加权。" },

  /* ---------- 门店流失看板（单日列，企微官方口径，T-1 出数） ---------- */
  "今日新增": { t: "今日新增",
    o: "本地口径（2026-12-04 起）：跟进关系表中今日主动添加的客户数，仅 add_way∈1..16。官方 new_contact_cnt 因混入继承/分配且无法剔除，已不再用于展示。",
    u: DOC_BEHAVIOR,
    d: "当日新增客户数合计，按门店归属聚合（本地跟进关系表，关系链口径）：仅统计主动添加（add_way∈1..16），离职/在职交接与管理员分配（add_way=201/202）不计入。",
    s: "本地跟进关系表实时聚合（官方 92132 口径混入继承/分配无法剔除，2026-12-04 起改用本地口径），随客户增量同步刷新，无需等待官方出数。" + METRIC_SRC_SCOPE,
    n: "新增为本地实时口径，全天可见；同表的「今日流失」仍为企业微信口径、次日出数，未出数时显示「待更新」。" },
  "昨日新增": { t: "昨日新增",
    o: "本地口径（2026-12-04 起）：跟进关系表中昨日主动添加的客户数，仅 add_way∈1..16。官方 new_contact_cnt 因混入继承/分配且无法剔除，已不再用于展示。",
    u: DOC_BEHAVIOR,
    d: "昨日新增客户数合计，按门店归属聚合；仅统计主动添加（add_way∈1..16），离职/在职交接与管理员分配（add_way=201/202）不计入。",
    s: "本地跟进关系表实时聚合（官方 92132 口径混入继承/分配无法剔除，2026-12-04 起改用本地口径）。" + METRIC_SRC_SCOPE },
  "今日流失": { t: "今日流失",
    o: "negative_feedback_cnt：删除/拉黑成员的客户数。",
    u: DOC_BEHAVIOR,
    d: "当日企业微信「删除/拉黑成员的客户数」合计，按门店归属聚合。",
    s: METRIC_SRC_STAT + METRIC_SRC_SCOPE,
    n: "企业微信次日出数，今日列在数据未出时显示「待更新」。" },
  "昨日流失": { t: "昨日流失",
    o: "negative_feedback_cnt：删除/拉黑成员的客户数，即将成员删除或加入黑名单的客户数。",
    u: DOC_BEHAVIOR,
    d: "昨日企业微信「删除/拉黑成员的客户数」合计，按门店归属聚合。",
    s: METRIC_SRC_STAT + METRIC_SRC_SCOPE },

  /* ---------- 朋友圈门店日报 KPI ---------- */
  "企业可见人次": { t: "企业可见人次",
    o: "get_moment_customer_list「获取客户朋友圈发表时选择的可见范围」：获取客户朋友圈创建时，选择的客户可见范围。",
    u: DOC_MOMENT,
    d: "企业发表的朋友圈，创建时选择的客户可见范围内的客户人次合计。企业发表条数按「成员 × 任务」对数计，不是任务条数。",
    s: "朋友圈门店日报表（按门店 × 任务日聚合），次日出数。" },
  "个人可见人次": { t: "个人可见人次",
    o: "get_moment_customer_list「获取客户朋友圈发表时选择的可见范围」。",
    u: DOC_MOMENT,
    d: "成员个人发表的朋友圈，创建时选择的客户可见范围内的客户人次合计（个人发表按创建人单成员估算）。",
    s: "朋友圈门店日报表，次日出数。" },
  "发表员工数": { t: "发表员工数",
    o: "get_moment_task「获取客户朋友圈企业发表的列表」：task_list.publish_status 成员发表状态，0 未发表，1 已发表。",
    u: DOC_MOMENT,
    d: "已发表朋友圈的成员数（按成员去重）。" },
  "评论数": { t: "评论数",
    o: "get_moment_comments「获取客户朋友圈的互动数据」：comment_list 评论列表。",
    u: DOC_MOMENT,
    d: "客户对朋友圈的评论数合计；已删除的朋友圈官方返回为空，按 0 计。",
    s: "朋友圈门店日报表，次日出数。" },
  "点赞数": { t: "点赞数",
    o: "get_moment_comments「获取客户朋友圈的互动数据」：like_list 点赞列表。",
    u: DOC_MOMENT,
    d: "客户对朋友圈的点赞数合计。",
    s: "朋友圈门店日报表，次日出数。" },
  "触达变化": { t: "触达变化",
    u: DOC_MOMENT,
    d: "当前窗口的日均可见人次，相比上一等长窗口的日均可见人次的变化幅度（%）。计算时剔除可见为 0 的日期。",
    s: "朋友圈门店日报表，次日出数。",
    n: "只有上一窗口日均可见 ≥ 100 时才计算，否则显示「—」；该指标为本系统参考指标。" },
  "发表员工": { t: "发表员工",
    u: DOC_MOMENT,
    d: "该门店日报对应的发表成员数（任务执行成员中已发表的去重人数）。" },
  "命中预警": { t: "命中预警",
    d: "该门店当日命中的朋友圈预警规则：送达率偏低 / 触达骤降 / 触达大增。",
    s: "每日 08:50 拉取门店日报后评估；三条规则为本系统定义。",
    n: "触达大增与触达骤降互斥（大增优先），送达率偏低可与任一规则同时命中。" },

  /* ---------- 成员操作日志 KPI（数据源：企业微信「获取成员操作记录」） ---------- */
  "操作次数": { t: "操作次数",
    u: DOC_OPER_LOG,
    d: "统计区间内成员操作记录的总条数（按成员 × 操作类型的日汇总合计）。",
    s: "企业微信「获取成员操作记录」接口，每日 04:00 拉取昨日数据。",
    w: "单日模式 = 当日合计；区间模式 = 区间合计。" },
  "操作成员数": { t: "操作成员数",
    u: DOC_OPER_LOG,
    d: "统计区间内有过操作记录的成员数（按成员去重）。" },
  "人均操作次数": { t: "人均操作次数",
    d: "操作次数 ÷ 操作成员数。" },
  "预警数": { t: "预警数",
    d: "统计区间内触发的成员操作预警条数（2026-12-04 起 4 条规则）。",
    n: "删除客户·单员工单日 >10（高）/ 删除客户·全司单日 >50（高）/ 新设备登录·单员工单日 >3（低）/ 锁定设备·全司单日 >10 人（低）。删除客户类已剔除离职继承与管理员分配（add_way=201/202）导致的交接；添加客户与全司总量不预警。阈值为本系统规则，可配置。" },
  "高风险预警": { t: "高风险预警",
    d: "统计区间内由高级别规则触发的预警条数：员工主动删除客户（单员工 >10 或全司 >50，已剔除交接）。" },

  /* ---------- 预警中心 KPI ---------- */
  "未处理预警": { t: "未处理预警",
    d: "统计区间内状态为「待处理」或「已认领」的预警条数。" },
  "高级别未处理": { t: "高级别未处理",
    d: "未处理预警中级别为「高」的条数（员工主动删除客户超阈值，已剔除交接；或客户拉黑/删除单门店 >50）。" },
  "已处理": { t: "已处理",
    d: "统计区间内已处理完成的预警条数。" },
  "命中值 vs 阈值": { t: "命中值 vs 阈值",
    o: "删除/拉黑取企业微信「联系客户统计」negative_feedback_cnt（官方口径）；新增客户取本地跟进关系表（仅主动添加 add_way∈1..16）——官方 new_contact_cnt 因混入继承/分配且无法剔除，2026-12-04 起不再用于评估。",
    u: DOC_BEHAVIOR,
    d: "规则评估当日，命中维度的指标实际值与规则配置的阈值及比较方向的对照。新增客户规则自 2026-12-04 起按本地口径评估（仅主动添加 add_way∈1..16，交接/分配不计），与全站新增数字一致；删除/拉黑规则仍按官方口径。",
    n: "同一规则同一统计日同一维度只生成一条记录；已处理/已忽略的记录若再次命中会重置为待处置。" },

  /* ---------- 离职继承监控 ---------- */
  "离职成员": { t: "离职成员",
    u: DOC_TRANSFER_HELP,
    d: "通讯录中状态为「已离职」的成员数。" },
  "待继承客户": { t: "待继承客户",
    u: DOC_TRANSFER_CUST,
    d: "离职成员名下、尚未分配接替人的有效跟进客户数。",
    n: "企业微信规则：客户在分配后 24 小时内未点「暂不添加」将自动添加接替成员；原成员离职超过 1 年的客户不能再通过接口分配。" },
  "待继承群": { t: "待继承群",
    u: DOC_TRANSFER_GROUP,
    d: "离职成员为群主、尚未转移群主的客户群数。",
    n: "企业微信规则：只有群主已离职的群才可继承；同一人的群每天最多分配 300 个给新群主。" },
  "近30天客户继承": { t: "近 30 天客户继承",
    u: DOC_TRANSFER_CUST,
    d: "最近 30 天内分配完成的离职成员客户数（仅计已完成状态）。" },
  "近30天群转移": { t: "近 30 天群转移",
    u: DOC_TRANSFER_GROUP,
    d: "最近 30 天内完成群主转移的客户群数（仅计已完成状态）。" },
  "待继承总量": { t: "待继承总量",
    d: "待继承客户 + 待继承群。" },
  "待分配客户数": { t: "待分配客户数",
    u: DOC_TRANSFER_CUST,
    d: "该离职成员名下尚未分配接替人的有效跟进客户数。" },
  "待转移群数": { t: "待转移群数",
    u: DOC_TRANSFER_GROUP,
    d: "该离职成员为群主、尚未转移群主的客户群数。" },

  /* ---------- 标签 ---------- */
  "有效客户基数": { t: "有效客户基数",
    d: "状态有效的客户总数，是标签覆盖率、占比类指标的分母。" },
  "已打标客户": { t: "已打标客户",
    u: DOC_MARK_TAG,
    d: "至少拥有 1 个企业标签的有效客户数（按客户去重）。",
    n: "企业微信规则：每个成员对同一个客户最多可以添加 3000 个标签。" },
  "打标覆盖率": { t: "打标覆盖率",
    d: "已打标客户 ÷ 有效客户基数 × 100%。" },
  "孤儿标签": { t: "孤儿标签",
    u: DOC_TAG,
    d: "客户身上存在、但企业标签库中已不存在的标签 ID 数量。",
    n: "通常是标签已在企业微信侧删除、或标签库尚未同步完成，可先执行标签同步再观察。" },
  "标签打标客户数": { t: "标签打标客户数",
    u: DOC_MARK_TAG,
    d: "打了该标签的有效客户数。" },
  "占基数比": { t: "占基数比",
    d: "标签打标客户数 ÷ 有效客户基数 × 100%。" },
  "标签数": { t: "标签数",
    u: DOC_MARK_TAG,
    d: "该客户身上的企业标签个数。" },
  "企业标签": { t: "企业标签",
    u: DOC_MARK_TAG,
    d: "该客户身上的企业标签名称，来自企业标签库。多个名称都在这一列里，右侧数字是这一列的个数。规则组标签不在这一列。" },
  "规则组标签": { t: "规则组标签",
    d: "该客户身上的规则组标签名称。只显示标签名，不显示规则组名。多个名称都在这一列里，右侧数字是这一列的个数。" },
  "个人标签": { t: "个人标签",
    d: "该客户身上的个人标签名称（企微跟进成员在客户详情里手动打的标签，每个跟进人自己的标签体系）。显示 分组名·标签名，多个名称都在这一列里，右侧数字是这一列的个数。个人标签没有 tag_id，只从客户详情（92114）读取落库。" },

  /* ---------- 群发任务 / 客户群列表 ---------- */
  "圈选目标数": { t: "圈选目标数",
    d: "按圈选条件命中的目标数量：发给客户 = 客户数，发给客户群 = 群数。",
    n: "按标签或全部客户圈选时，由企业微信侧执行，以企业微信返回为准。" },
  "成员数": { t: "成员数",
    d: "客户群当前成员数（含客户与员工）。" },
  "送达客户": { t: "送达客户",
    u: DOC_MOMENT,
    d: "该任务发表后实际可在微信朋友圈查看的客户人次（按成员明细汇总），口径同「送达人次」。" },
  "成员(已发表)": { t: "成员（已发表）",
    u: DOC_MOMENT,
    d: "任务的执行成员数，括号内为其中已发表的人数（企业微信成员发表状态 publish_status=1）。" }
};

/* ---- 注入：表头 / KPI 标题旁自动加小问号（命中字典才显示，非指标字段不出现） ---- */
function mqKeyOf(el){
  var mk = el.getAttribute("data-mk");
  if(mk) return METRIC_DOCS[mk] ? mk : null;
  var t = (el.textContent || "").replace(/\s+/g, " ").replace(/[▲▼]/g, "").replace(/^ | $/g, "");
  if(!t) return null;
  var pg = el.closest ? el.closest("section[id^='page-'],[data-page]") : null;
  var pid = pg ? (pg.id || pg.getAttribute("data-page") || "") : "";
  if(pid && METRIC_DOCS[pid + "|" + t]) return pid + "|" + t;
  /* 同页同名异义：KPI 卡与表头用类型前缀区分（"kpi:文本" / "th:文本"），优先于通用键 */
  var pre = el.tagName === "TH" ? "th:" : (el.classList.contains("kpi-label") ? "kpi:" : "");
  if(pre && METRIC_DOCS[pre + t]) return pre + t;
  return METRIC_DOCS[t] ? t : null;
}
function mqInject(root){
  var list = root && root.querySelectorAll ? root.querySelectorAll("th,.kpi-label,[data-mk]") : [];
  var n = 0;
  for(var i = 0; i < list.length; i++){
    var el = list[i];
    if(el.classList.contains("mq") || el.querySelector(".mq")) continue;   /* 跳过问号自身，防自递归 */
    var key = mqKeyOf(el);
    if(!key) continue;
    var b = document.createElement("button");
    b.type = "button";
    b.className = "mq";
    b.setAttribute("data-mq", key);   /* 注意：不能叫 data-mk —— 否则会被本函数的选择器再次命中，形成自递归注入 */
    b.setAttribute("aria-label", "查看「" + (METRIC_DOCS[key].t || key) + "」口径说明");
    b.setAttribute("aria-haspopup", "dialog");
    b.innerHTML = '<svg class="ico"><use href="#i-help"/></svg>';
    b.addEventListener("click", function(e){
      e.stopPropagation(); e.preventDefault();
      openMetric(this.getAttribute("data-mq"));
    });
    el.appendChild(b);
    n++;
  }
  return n;
}
/* 动态渲染的表头 / KPI 卡：DOM 变化后合并到下一轮事件循环补注入（自身插入会再触发一轮，随即收敛）。
   用 setTimeout 而非 requestAnimationFrame：后台标签页 rAF 不触发，切回时才补；setTimeout 任何可见性下都会执行 */
var mqTimer = 0;
function mqSchedule(){
  if(mqTimer) return;
  mqTimer = setTimeout(function(){
    mqTimer = 0; mqInject(document.body);
  }, 0);
}
if(window.MutationObserver && document.body){
  new MutationObserver(function(){ mqSchedule(); }).observe(document.body, { childList: true, subtree: true });
}

/* ---- 弹框：屏幕居中（复用 .mask flex 居中），Esc / 遮罩 / 关闭按钮均可关闭，关闭后焦点回到问号 ---- */
var metricLastFocus = null;
function mqSec(title, body){
  return body ? '<div class="mq-sec"><dt>' + title + '</dt><dd>' + esc(body) + '</dd></div>' : "";
}
function openMetric(key){
  var doc = METRIC_DOCS[key];
  if(!doc) return;
  metricLastFocus = document.activeElement;
  $("m-metric-title").textContent = doc.t || "指标口径";
  var hasO = !!doc.o;
  var html = '<div class="mq-src"><span class="tag ' + (hasO ? "primary" : "neutral") + '">'
    + (hasO ? "企业微信官方指标" : "本系统指标") + "</span></div>";
  html += "<dl class=\"mq-meta\">"
    + mqSec("企业微信官方定义", doc.o)
    + (doc.u && hasO ? '<div class="mq-sec"><dd><a class="mq-link" href="' + doc.u + '" target="_blank" rel="noopener noreferrer">查看企业微信官方文档 ↗</a></dd></div>' : "")
    + mqSec(hasO ? "本系统口径" : "口径说明", doc.d)
    + mqSec("数据来源与出数时间", doc.s)
    + mqSec("统计窗口", doc.w)
    + mqSec("使用提示", doc.n)
    + "</dl>";
  $("m-metric-body").innerHTML = html;
  openModal("m-metric");
  var x = document.querySelector("#m-metric .m-x");
  if(x && x.focus) x.focus({ preventScroll: true });
}
function closeMetric(){
  closeModal("m-metric");
  if(metricLastFocus && document.contains(metricLastFocus) && metricLastFocus.focus){
    metricLastFocus.focus({ preventScroll: true });
  }
  metricLastFocus = null;
}
document.addEventListener("keydown", function(e){
  if(e.key !== "Escape") return;
  var m = $("m-metric");
  if(!m || !m.classList.contains("open")) return;
  var masks = document.querySelectorAll(".mask.open");
  if(masks[masks.length - 1] !== m) return;   /* 仅当是最上层弹窗时响应 */
  closeMetric();
});
(function(){
  var m = $("m-metric");
  if(m) m.addEventListener("click", function(e){ if(e.target === m) closeMetric(); });
})();
mqInject(document.body);
