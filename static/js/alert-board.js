/* ================================================================
   统一预警看板（feat/alert-board-v2）
   契约：docs/ALERT_BOARD_CONTRACT.md 第三节（看板 API 契约）+ 第七节（前端页面接入）
   - 卡片墙：GET /api/v1/wecom/alert-board/cards（按 domain 分组；组内保持后端排序，前端不重排）
   - 弹层明细：GET /api/v1/wecom/alert-board/records（状态页签 + 分页）
   - 处置：复用 admin.js 的 alertDispOps / bindDispButtons / openAlertDisp，不另写一套处置逻辑
   - 跳转：drill.page → 既有明细页（operlog / stats / lossdetail / moments），填现有筛选控件后触发一次加载
   风格：与 admin.js 保持一致（ES5：var + function(){} + 字符串拼接；async/await 沿用现有写法）
   ================================================================ */
"use strict";

var AB_API = "/api/v1/wecom/alert-board";
var AB_PAGE_SIZE = 20;
/* 卡片墙分组顺序（契约 7.3：客户 / 操作 / 朋友圈）；组内顺序完全沿用后端返回 */
var AB_DOMAIN_ORDER = ["customer", "operation", "moment"];
var AB_STATUS_TABS = [
  { st: "pending", name: "待处置" },
  { st: "claimed", name: "已认领" },
  { st: "resolved", name: "已处置" },
  { st: "ignored", name: "已忽略" },
  { st: "all", name: "全部" }
];
var abState = {
  includeHistory: false,   /* 契约四：默认只统计近 30 天，include_history=true 看全量历史积压 */
  cards: [],
  summary: null,
  m: { ruleKey: "", card: null, status: "pending", page: 1, pages: 1, total: 0, rows: [] }
};

/* ---------- 小工具 ---------- */
/* 契约 3.2 的统一状态串（pending/claimed/resolved/ignored）→ admin.js 处置组件用的四态 int。
   仅用于渲染（alertDispTag / alertDispOps 的入参），不参与任何请求参数构造。 */
function abDispSt(s){ return s === "resolved" ? 1 : s === "ignored" ? 2 : s === "claimed" ? 3 : 0; }
/* 契约 source（w8 / alertcenter / moment）→ openAlertDisp / DISP_ACTIONS 的 source key（w8 / oper / moment） */
function abDispSource(src){ return src === "alertcenter" ? "oper" : (src === "moment" ? "moment" : "w8"); }
/* 各源处置权限点与可用动作：与 admin.js 三个既有调用点保持一致（6584 / 8713 / 8264 行） */
function abDispPerm(src){
  return src === "alertcenter" ? "wecom:alertcenter:manage" : (src === "moment" ? "wecom:moment:create" : "wecom:alert:config");
}
function abDispActions(src){
  return src === "moment" ? ["claim", "resolve", "ignore"] : ["claim", "resolve", "ignore", "reset"];
}
function abLvClass(level){ return level === "high" ? "high" : (level === "mid" ? "mid" : "low"); }
function abLvLabel(c){
  if(c && c.level_label) return c.level_label;
  return c && c.level === "high" ? "高级" : (c && c.level === "mid" ? "中级" : "低级");
}
function abNum(v){ return v == null ? "—" : esc(fmtNum(v)); }
function abFindCard(key){
  var hit = null;
  (abState.cards || []).forEach(function(c){ if(c.rule_key === key) hit = c; });
  return hit;
}
/* 向上找最近的带属性元素（ES5 写法，避免依赖 Element.closest 的旧浏览器差异） */
function abClosestAttr(el, attr){
  while(el && el !== document.body){
    if(el.getAttribute && el.getAttribute(attr) != null) return el;
    el = el.parentNode;
  }
  return null;
}

/* ================================================================
   1. 卡片墙加载与渲染
   ================================================================ */
async function loadAlertBoard(){
  var box = $("ab-cards"), sum = $("ab-summary");
  if(!box || !sum) return;
  sum.innerHTML = "";
  box.innerHTML = '<div class="ab-empty">加载中…</div>';
  var url = AB_API + "/cards?include_history=" + (abState.includeHistory ? "true" : "false");
  try{
    var data = await api("GET", url);
    abState.cards = data.cards || [];
    abState.summary = data.summary || {};
    abRenderSummary(abState.summary);
    abRenderCards(abState.cards);
  }catch(e){
    /* 接口未发布（404）或异常时给友好错误态，不造数据、不改契约 */
    sum.innerHTML = "";
    box.innerHTML = '<div class="ab-err">'
      + '<div class="ab-err-t">预警看板暂时无法加载</div>'
      + '<div class="ab-err-d">' + esc(e.message || "网络异常") + '　看板接口（/api/v1/wecom/alert-board/cards）可能尚未发布或网络异常，请稍后重试。</div>'
      + '<button class="btn" id="ab-retry">重试</button>'
      + '</div>';
    var rb = $("ab-retry");
    if(rb) rb.onclick = function(){ loadAlertBoard(); };
  }
}

/* 顶部汇总条：6 个小 KPI（复用 .kpi / .kpi-label / .kpi-num / .kpi-sub） */
function abRenderSummary(s){
  var el = $("ab-summary");
  if(!el) return;
  s = s || {};
  var items = [
    { k: "待处置总数", v: abNum(s.total_pending), cls: "ab-kpi-total", sub: "未处置 + 已认领" },
    { k: "高级", v: abNum(s.high), cls: "ab-kpi-high", sub: "需优先核实" },
    { k: "中级", v: abNum(s.mid), cls: "ab-kpi-mid", sub: "关注趋势" },
    { k: "低级", v: abNum(s.low), cls: "ab-kpi-low", sub: "提示性" },
    { k: "今日新增", v: abNum(s.today_new), cls: "", sub: "命中日期=今日" },
    { k: "最近命中日期", v: s.latest_hit_date ? esc(s.latest_hit_date) : "—", cls: "ab-kpi-date", sub: abState.includeHistory ? "含历史积压" : "近 30 天" }
  ];
  el.innerHTML = '<div class="ab-sum">' + items.map(function(it){
    return '<div class="kpi ab-kpi ' + it.cls + '">'
      + '<div class="kpi-label">' + esc(it.k) + '</div>'
      + '<div class="kpi-num">' + it.v + '</div>'
      + '<div class="kpi-sub">' + esc(it.sub) + '</div>'
      + '</div>';
  }).join("") + '</div>';
}

/* 按 domain 分组：分组顺序固定，组内保持后端返回顺序（后端已按 level → pending_count 排序） */
function abGroupCards(cards){
  var groups = [], seen = {};
  AB_DOMAIN_ORDER.forEach(function(d){
    var list = cards.filter(function(c){ return c.domain === d; });
    if(list.length){
      groups.push({ domain: d, label: list[0].domain_label || d, cards: list });
      seen[d] = true;
    }
  });
  /* 兜底：后端若返回契约外的 domain，原样追加一组，不丢卡 */
  cards.forEach(function(c){
    if(!seen[c.domain]){
      seen[c.domain] = true;
      groups.push({ domain: c.domain, label: c.domain_label || c.domain || "其他", cards: cards.filter(function(x){ return x.domain === c.domain; }) });
    }
  });
  return groups;
}

function abRenderCards(cards){
  var box = $("ab-cards");
  if(!box) return;
  if(!cards.length){
    box.innerHTML = '<div class="ab-empty">暂无预警规则数据</div>';
    return;
  }
  var html = abGroupCards(cards).map(function(g){
    var pending = 0;
    g.cards.forEach(function(c){ pending += (c.pending_count || 0); });
    return '<div class="ab-group">'
      + '<div class="ab-group-hd"><span class="ab-group-name">' + esc(g.label) + '</span>'
      + '<span class="ab-group-cnt">' + g.cards.length + ' 类规则 · 待处置 ' + esc(fmtNum(pending)) + '</span></div>'
      + '<div class="ab-wall">' + g.cards.map(abCardHTML).join("") + '</div>'
      + '</div>';
  }).join("");
  box.innerHTML = html;
  abBindCardEvents(box);
}

/* 单张卡片：左侧级别色条 + 级别徽标（双编码）+ 规则名/维度/阈值 + 大号待处置数 + hover 浮出操作 */
function abCardHTML(c){
  var pending = c.pending_count || 0;
  var lv = abLvClass(c.level);
  var chips = "";
  if((c.claimed_count || 0) > 0) chips += '<span class="ab-chip">已认领 ' + abNum(c.claimed_count) + '</span>';
  if((c.today_new || 0) > 0) chips += '<span class="ab-chip ab-chip-new">今日 +' + abNum(c.today_new) + '</span>';
  var foot = "最近命中 " + (c.latest_hit_date ? esc(c.latest_hit_date) : "—")
    + " · 最大命中值 " + abNum(c.max_hit_value);
  return '<div class="card ab-card ab-lv-' + lv + (pending > 0 ? ' ab-has' : ' ab-zero') + '"'
    + ' data-ab-card="' + esc(c.rule_key) + '" role="button" tabindex="0"'
    + ' aria-label="' + esc(c.rule_name) + '，待处置 ' + pending + ' 条，点击查看明细">'
    + '<button class="ab-jump" data-ab-jump="' + esc(c.rule_key) + '" title="跳转到明细页">跳转明细页 ↗</button>'
    + '<div class="ab-hd"><span class="ab-lv-tag">' + esc(abLvLabel(c)) + '</span>'
    + '<span class="ab-name">' + esc(c.rule_name) + '</span></div>'
    + '<div class="ab-meta">' + esc(c.dimension_label || "") + (c.threshold_text ? ' · 阈值 ' + esc(c.threshold_text) : "") + '</div>'
    + '<div class="ab-num-row"><div class="ab-num">' + abNum(pending) + '</div>'
    + '<div class="ab-num-lbl">待处置</div>'
    + '<div class="ab-side">' + chips + '</div></div>'
    + '<div class="ab-foot">' + foot + '</div>'
    + '<div class="ab-desc">' + esc(c.description || "") + '</div>'
    + '<div class="ab-more">查看明细 ›</div>'
    + '</div>';
}

/* 卡片事件：整卡点击开弹层；右上角「跳转明细页」用 stopPropagation 阻止冒泡到卡片 */
function abBindCardEvents(box){
  Array.prototype.forEach.call(box.querySelectorAll("[data-ab-jump]"), function(btn){
    btn.onclick = function(e){
      e.stopPropagation();
      abDrill(btn.getAttribute("data-ab-jump"));
    };
  });
  box.onclick = function(e){
    var card = abClosestAttr(e.target, "data-ab-card");
    if(!card) return;
    abOpenModal(card.getAttribute("data-ab-card"));
  };
  box.onkeydown = function(e){
    if(e.key !== "Enter" && e.key !== " ") return;
    var card = abClosestAttr(e.target, "data-ab-card");
    if(!card || e.target.getAttribute("data-ab-jump") != null) return;
    e.preventDefault();
    abOpenModal(card.getAttribute("data-ab-card"));
  };
}

/* ================================================================
   2. 弹层明细（点击卡片）
   ================================================================ */
function abOpenModal(ruleKey){
  var c = abFindCard(ruleKey);
  if(!c) return;
  var m = abState.m;
  m.ruleKey = ruleKey; m.card = c; m.status = "pending"; m.page = 1; m.rows = [];
  var modal = $("ab-modal");
  if(!modal) return;
  $("ab-m-title").innerHTML = '<span class="ab-lv-tag ab-lv-tag-' + abLvClass(c.level) + '">' + esc(abLvLabel(c)) + '</span>'
    + '<span class="ab-m-name">' + esc(c.rule_name) + '</span>';
  $("ab-m-sub").textContent = (c.dimension_label || "") + (c.threshold_text ? " · 阈值 " + c.threshold_text : "")
    + (c.description ? "　" + c.description : "");
  abRenderTabs();
  modal.hidden = false;
  document.body.classList.add("ab-modal-open");
  abLoadRecords();
}

function abCloseModal(){
  var modal = $("ab-modal");
  if(!modal || modal.hidden) return;
  modal.hidden = true;
  document.body.classList.remove("ab-modal-open");
}

function abRenderTabs(){
  var box = $("ab-m-tabs");
  if(!box) return;
  var cur = abState.m.status;
  box.innerHTML = AB_STATUS_TABS.map(function(t){
    return '<div class="seg-item' + (t.st === cur ? " active" : "") + '" data-ab-st="' + t.st + '">' + esc(t.name) + '</div>';
  }).join("");
}

async function abLoadRecords(){
  var m = abState.m;
  var tb = $("ab-m-tb");
  if(!tb) return;
  tb.innerHTML = '<tr><td colspan="7"><div class="ab-empty">加载中…</div></td></tr>';
  var url = AB_API + "/records?rule_key=" + encodeURIComponent(m.ruleKey)
    + "&status=" + encodeURIComponent(m.status)
    + "&page=" + m.page + "&page_size=" + AB_PAGE_SIZE
    + "&include_history=" + (abState.includeHistory ? "true" : "false");
  try{
    var data = await api("GET", url);
    m.total = data.total || 0;
    m.pages = Math.max(1, Math.ceil(m.total / (data.page_size || AB_PAGE_SIZE)));
    if(m.page > m.pages){ m.page = m.pages; return abLoadRecords(); }
    m.rows = data.items || [];
    abRenderRecords();
  }catch(e){
    m.rows = [];
    m.total = 0; m.pages = 1;
    $("ab-m-total").textContent = "共 0 条";
    $("ab-m-cur").textContent = "1 / 1";
    $("ab-m-prev").disabled = true;
    $("ab-m-next").disabled = true;
    tb.innerHTML = '<tr><td colspan="7"><div class="ab-empty">明细加载失败：' + esc(e.message || "网络异常") + '</div></td></tr>';
  }
}

function abRenderRecords(){
  var m = abState.m, tb = $("ab-m-tb");
  $("ab-m-total").textContent = "共 " + fmtNum(m.total) + " 条";
  $("ab-m-cur").textContent = m.page + " / " + m.pages;
  $("ab-m-prev").disabled = m.page <= 1;
  $("ab-m-next").disabled = m.page >= m.pages;
  if(!m.rows.length){
    tb.innerHTML = '<tr><td colspan="7"><div class="ab-empty">该状态下暂无记录</div></td></tr>';
    return;
  }
  tb.innerHTML = m.rows.map(function(r, i){
    var st = abDispSt(r.status);
    var src = r.source || "w8";
    var dim = '<div class="cell-main">' + esc(r.dimension_name || r.dimension_key || "—") + '</div>'
      + (r.store_name ? '<div class="cell-sub">' + esc(r.store_name) + '</div>' : "");
    return "<tr>"
      + "<td>" + esc(r.hit_date || "—") + "</td>"
      + "<td>" + dim + "</td>"
      + '<td class="num">' + abNum(r.hit_value) + "</td>"
      + '<td class="num">' + abNum(r.threshold) + "</td>"
      + '<td class="ab-detail-cell">' + esc(r.detail_text || "") + "</td>"
      + "<td>" + alertDispTag(st, r.handled_by, r.handled_at) + "</td>"
      + "<td>" + alertDispOps(st, abDispPerm(src), abDispActions(src), i) + "</td>"
      + "</tr>";
  }).join("");
  /* 处置按钮统一走 admin.js 既有链路：bindDispButtons → openAlertDisp（弹层为 m-alertdisp），
     处置成功后回调里刷新明细 + 卡片墙（待处置数实时减） */
  bindDispButtons(tb, abDispSource(m.rows[0].source || "w8"), m.rows, function(r){
    return (r.rule_name || m.card.rule_name) + "｜" + (r.hit_date || "—")
      + "｜" + (r.dimension_name || r.dimension_key || "—")
      + (r.store_name ? "（" + r.store_name + "）" : "");
  }, function(){ abLoadRecords(); loadAlertBoard(); });
}

/* ================================================================
   3. 跳转到既有明细页（契约 7.4）
   ================================================================ */
/* 目标页下拉多为异步填充：轮询到选项出现（或超时约 3s）后再赋值，赋值后回调触发一次加载 */
function abApplySelect(id, value, cb, tries){
  var sel = $(id);
  tries = tries || 0;
  if(!sel || value == null || value === ""){ if(cb) cb(); return; }
  var has = false;
  Array.prototype.forEach.call(sel.options, function(o){ if(o.value === String(value)) has = true; });
  if(has || tries >= 20){
    if(has) sel.value = String(value);
    if(cb) cb();
    return;
  }
  setTimeout(function(){ abApplySelect(id, value, cb, tries + 1); }, 150);
}
function abSetInput(id, value){
  var el = $(id);
  if(el && value != null && value !== "") el.value = String(value);
}
/* 起止日期 → 统计看板「趋势范围」下拉（近 7/30/90/180 天）；跨档或缺失返回 null（保持页面默认） */
function abDaysFromRange(start, end){
  if(!start || !end) return null;
  var d1 = new Date(start), d2 = new Date(end);
  if(isNaN(d1.getTime()) || isNaN(d2.getTime())) return null;
  var days = Math.round((d2.getTime() - d1.getTime()) / 86400000) + 1;
  if(days <= 7) return "7";
  if(days <= 30) return "30";
  if(days <= 90) return "90";
  if(days <= 180) return "180";
  return null;
}
/* 统计看板页签切换（复刻 admin.js #stat-seg 点击逻辑，避免直接触发两次整页加载） */
function abSwitchStatTab(tab){
  if(typeof statTab === "undefined") return;
  statTab = tab;
  Array.prototype.forEach.call(document.querySelectorAll("#stat-seg .seg-item"), function(x){
    x.classList.toggle("active", x.dataset.tab === tab);
  });
  $("stat-tab-grp").style.display = tab === "grp" ? "" : "none";
  $("stat-tab-mem").style.display = tab === "mem" ? "" : "none";
  $("stat-tab-bench").style.display = tab === "bench" ? "" : "none";
}

function abDrill(ruleKey){
  var c = abFindCard(ruleKey);
  if(!c || !c.drill){ showMsg("该规则未配置明细页跳转", "error"); return; }
  var page = c.drill.page, p = c.drill.params || {};
  if(page === "operlog"){ abDrillOperlog(p); }
  else if(page === "stats"){ abDrillStats(p, false); }
  else if(page === "lossdetail"){ abDrillStats(p, true); }
  else if(page === "moments"){ abDrillMoments(p); }
  else { showMsg("未知的明细页类型：" + page, "error"); }
}

/* operlog → 操作预警页（page-operalert）
   现有控件：oa-status / oa-level / oa-month / oa-store（见 index.html #page-operalert）。
   - store_dept_id → oa-store（选项由 loadOaStoreOptions 异步填充）
   - start/end → oa-month（该页无起止日期输入，只有「月份」下拉）：起止同月取该月，跨月取起始月
   - rule_code：操作预警页没有规则筛选控件（列表按 rule_code 列展示），故不带该参数（降级，见交付说明） */
function abDrillOperlog(p){
  openTab("operalert");   /* onPageShown → loadOperAlertCenter()（含月份/门店下拉异步加载 + 首轮列表） */
  var month = "";
  if(p.start){ month = String(p.start).slice(0, 7); }
  if(p.end && String(p.end).slice(0, 7) !== month) month = String(p.start || p.end).slice(0, 7);
  abApplySelect("oa-month", month, function(){
    abApplySelect("oa-store", p.store_dept_id, function(){
      oaState.page = 1;
      loadOaAlerts();
    });
  });
}

/* stats / lossdetail → 统计看板（page-statboard）的「成员」页签
   现有控件：stat-days / stat-trend-store（趋势）与 stat-loss-store / stat-loss-start / stat-loss-end（流失明细）。
   - stats：store_dept_id → stat-trend-store；start/end → stat-days（就近档位，跨档保持默认）
   - lossdetail：store_dept_id → stat-loss-store；start/end → stat-loss-start / stat-loss-end，并滚到流失明细卡 */
function abDrillStats(p, isLoss){
  abSwitchStatTab("mem");
  openTab("statboard");   /* onPageShown → loadStatBoard()（按已切换的 statTab 加载成员页签） */
  if(isLoss){
    abSetInput("stat-loss-start", p.start);
    abSetInput("stat-loss-end", p.end);
    abApplySelect("stat-loss-store", p.store_dept_id, function(){
      loadLossDetail(1);
      var card = $("tb-lossdetail");
      var wrap = card && card.closest ? card.closest(".card") : null;
      if(wrap && wrap.scrollIntoView) wrap.scrollIntoView({ behavior: "smooth", block: "start" });
    });
    return;
  }
  var days = abDaysFromRange(p.start, p.end);
  if(days) abSetInput("stat-days", days);
  abApplySelect("stat-trend-store", p.store_dept_id, function(){
    loadStatTrend();
  });
}

/* moments → 朋友圈页（page-momentlist）的数据预警区块
   现有控件：moment-alert-rule（publish_low / reach_drop / reach_spike）、moment-alert-date。
   契约的 deliver_rate_low / no_publish 在该下拉里没有对应选项 → abApplySelect 找不到选项时自动跳过（降级）。 */
function abDrillMoments(p){
  openTab("momentlist");   /* onPageShown → loadMoments() + loadMomentAlerts() */
  abSetInput("moment-alert-date", p.date);
  abApplySelect("moment-alert-rule", p.rule_code, function(){
    loadMomentAlerts(1);   /* 内部会把 momentAlertPage 置 1 */
  });
}

/* ================================================================
   4. 事件注册（不改 admin.js 初始化流程）
   ================================================================ */
function abInit(){
  var rf = $("ab-refresh"), hi = $("ab-history");
  if(rf) rf.onclick = function(){ loadAlertBoard(); };
  if(hi) hi.onclick = function(){
    abState.includeHistory = !abState.includeHistory;
    hi.classList.toggle("active", abState.includeHistory);
    hi.textContent = abState.includeHistory ? "仅看近 30 天" : "含历史积压";
    loadAlertBoard();
  };
  var modal = $("ab-modal");
  if(modal){
    /* 点击遮罩关闭（点在遮罩本身而非对话框内） */
    modal.addEventListener("click", function(e){ if(e.target === modal) abCloseModal(); });
  }
  var x = $("ab-m-x");
  if(x) x.onclick = function(){ abCloseModal(); };
  var tabs = $("ab-m-tabs");
  if(tabs){
    tabs.onclick = function(e){
      var t = abClosestAttr(e.target, "data-ab-st");
      if(!t) return;
      var st = t.getAttribute("data-ab-st");
      if(st === abState.m.status) return;
      abState.m.status = st; abState.m.page = 1;
      abRenderTabs();
      abLoadRecords();
    };
  }
  var prev = $("ab-m-prev"), next = $("ab-m-next");
  if(prev) prev.onclick = function(){ if(abState.m.page > 1){ abState.m.page--; abLoadRecords(); } };
  if(next) next.onclick = function(){ if(abState.m.page < abState.m.pages){ abState.m.page++; abLoadRecords(); } };
  /* ESC 关闭：仅当本弹层在最上层（无 .mask.open 的处置弹层）时响应 */
  document.addEventListener("keydown", function(e){
    if(e.key !== "Escape") return;
    var m = $("ab-modal");
    if(!m || m.hidden) return;
    if(document.querySelectorAll(".mask.open").length) return;
    abCloseModal();
  });
}
if(document.readyState === "loading"){
  document.addEventListener("DOMContentLoaded", abInit);
}else{
  abInit();
}
