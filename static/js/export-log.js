/* ==================== 导出日志页（feat/export-log-and-perf，2026-12-08） ====================
   职责：展示每次导出任务的实时进度与历史记录。
   - 字段：操作人 / 导出参数 / 开始·结束时间 / 当前进度 / 状态 / 耗时 / 结果 / 错误信息
   - 筛选：时间区间 / 状态 / 操作人 / 导出类型（后端筛选，前端只传条件）
   - 实时：running/pending 任务走 1.5s 轮询；也可勾选整页 5s 自动刷新

   严格边界：前端**不加工任何导出明细**，只读后端任务元数据。
   依赖（admin.js 提供）：api()、$()、showMsg()、esc()、fmtNum() */
var EXLOG_API = "/api/v1/wecom/exports";
var exlogState = { page: 1, pageSize: 20, total: 0, timer: null, poll: {}, typesLoaded: false };

/* ---------- 下载：先换一次性票据，再走浏览器原生下载 ----------
   与导出中心同口径：会话 token 只经 Authorization 头发送，浏览器导航请求不带
   自定义头 → 直接链 /download 必然 401（2026-12-14 线上缺陷）。
   票据 60s 有效、一次性、绑定「本人 + 本任务」，下载由浏览器流式落盘。 */
async function exlogDownload(taskId){
  try{
    var r = await api("POST", EXLOG_API + "/" + taskId + "/download-ticket", {});
    if(!r || !r.url){ showMsg("下载失败：未取得下载凭证", "error"); return; }
    var a = document.createElement("a");
    a.href = r.url;
    a.target = "_blank";
    a.rel = "noopener";
    document.body.appendChild(a);
    a.click();
    a.remove();
  }catch(e){
    showMsg("下载失败：" + (e && e.message ? e.message : "未知错误"), "error");
  }
}

/* ---------- 格式化 ---------- */
function exlogDur(ms){
  if(ms == null) return "—";
  var n = Number(ms);
  if(n < 1000) return n + " ms";
  if(n < 60000) return (n / 1000).toFixed(1) + " 秒";
  var m = Math.floor(n / 60000), s = Math.round((n % 60000) / 1000);
  return m + " 分 " + s + " 秒";
}
function exlogSize(bytes){
  var n = Number(bytes || 0);
  if(n < 1024) return n + " B";
  if(n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
  return (n / 1024 / 1024).toFixed(1) + " MB";
}
function exlogTime(v){
  if(!v) return "—";
  return esc(String(v).slice(0, 19).replace("T", " "));
}
/* 参数摘要：只展示筛选条件键值，键名转中文（后端只存筛选条件，不含明细） */
var EXLOG_PARAM_LABEL = {
  keyword: "关键字", follow_userid: "跟进成员", store_dept_id: "门店", tag_id: "标签",
  follow_state: "跟进状态", add_way: "添加来源", add_time_start: "添加起",
  add_time_end: "添加止", status: "客户状态", member_userid: "成员",
  loss_date_start: "流失起", loss_date_end: "流失止", start_date: "起", end_date: "止",
  start: "起", end: "止", oper_type: "操作类型", userid: "成员", order_by: "排序字段",
  order_dir: "排序方向"
};
function exlogParamsText(params){
  var keys = Object.keys(params || {});
  if(!keys.length) return '<span class="cell-sub">无筛选条件（全部）</span>';
  return keys.map(function(k){
    var label = EXLOG_PARAM_LABEL[k] || k;
    return '<span class="tag info" style="margin:1px 2px 1px 0">' + esc(label) + "：" + esc(String(params[k])) + "</span>";
  }).join("");
}
function exlogStatusTag(status){
  var map = {
    pending: ["排队中", "info"], running: ["生成中", "primary"],
    success: ["已完成", "success"], failed: ["失败", "danger"], expired: ["文件已过期", "warning"]
  };
  var m = map[status] || [status, "info"];
  return '<span class="tag ' + m[1] + '">' + esc(m[0]) + "</span>";
}

/* ---------- 查询条件 ---------- */
function exlogQuery(){
  var q = "?page=" + exlogState.page + "&page_size=" + exlogState.pageSize;
  var st = $("exlog-status").value;
  if(st) q += "&status=" + encodeURIComponent(st);
  var tp = $("exlog-type").value;
  if(tp) q += "&export_type=" + encodeURIComponent(tp);
  var un = $("exlog-username").value.trim();
  if(un) q += "&username=" + encodeURIComponent(un);
  var d1 = $("exlog-start").value;
  if(d1) q += "&start=" + encodeURIComponent(d1);
  var d2 = $("exlog-end").value;
  if(d2) q += "&end=" + encodeURIComponent(d2);
  return q;
}

/* ---------- 列表 ---------- */
async function loadExportLog(){
  var tb = $("tb-exlog");
  if(!tb) return;
  try{
    var q = exlogQuery();
    var data = await api("GET", EXLOG_API + "/logs" + q);
    exlogState.total = data.total || 0;
    renderExportLogRows(data.items || []);
    renderExportLogPager(data);
    /* 记录范围提示：有导出日志权限=全员；否则仅本人 */
    var tip = $("exlog-scope-text");
    if(tip){
      tip.textContent = data.scoped_all
        ? "记录范围：全员导出记录（当前账号具备导出日志查看权限）。参数仅含筛选条件，不含任何客户明细；导出文件默认保留 24 小时。"
        : "记录范围：仅本人提交的导出任务（如需查看全员记录，请联系管理员授予「导出日志查看」权限）。";
    }
    /* 进行中的任务续上轮询 */
    (data.items || []).forEach(function(t){
      if(t.status === "pending" || t.status === "running") exlogPollTask(t.id);
      else exlogStopPoll(t.id);
    });
  }catch(e){
    tb.innerHTML = '<tr><td colspan="11"><div class="empty">加载失败：' + esc(e.message) + "</div></td></tr>";
  }
  loadExportLogSummary();
}

function renderExportLogRows(items){
  var tb = $("tb-exlog");
  if(!items.length){
    tb.innerHTML = '<tr><td colspan="11"><div class="empty">当前筛选条件下无导出记录</div></td></tr>';
    return;
  }
  tb.innerHTML = items.map(function(t){
    var prog = Math.max(0, Math.min(100, Number(t.progress || 0)));
    var result = t.status === "failed"
      ? '<span style="color:var(--danger)">' + esc(t.error_msg || "导出失败") + "</span>"
      : (t.result_summary ? esc(t.result_summary) : '<span class="cell-sub">—</span>');
    var act = "";
    if(t.status === "success" && t.downloadable){
      /* 必须先换票据：浏览器原生导航不带 Authorization 头，直接链 /download 必然 401 */
      act = '<button class="btn btn-primary" onclick="exlogDownload(' + t.id + ')">下载</button>';
    }else if(t.status === "failed"){
      act = '<span class="cell-sub">—</span>';
    }else if(t.status === "expired"){
      act = '<span class="cell-sub">文件已清理</span>';
    }else{
      act = '<span class="cell-sub">生成中…</span>';
    }
    return '<tr data-id="' + t.id + '">'
      + "<td>" + t.id + "</td>"
      + "<td>" + exlogTime(t.create_time) + "</td>"
      + "<td>" + esc(t.username || "—") + "</td>"
      + "<td>" + esc(t.export_label || t.export_type) + "</td>"
      + '<td style="max-width:260px">' + exlogParamsText(t.params) + "</td>"
      + '<td class="cell-sub">' + exlogTime(t.start_time) + "<br>" + exlogTime(t.end_time) + "</td>"
      + "<td>" + '<div class="ex-bar" style="margin:0"><i style="width:' + prog + '%"></i></div>'
        + '<div class="cell-sub">' + (t.processed || 0) + " / " + (t.total || 0) + " 条（" + prog + "%）</div></td>"
      + "<td>" + exlogStatusTag(t.status) + "</td>"
      + "<td>" + exlogDur(t.duration_ms) + "</td>"
      + '<td style="max-width:240px">' + result + "</td>"
      + "<td>" + act + "</td>"
      + "</tr>";
  }).join("");
}

function renderExportLogPager(data){
  var pages = Math.max(1, Math.ceil((data.total || 0) / exlogState.pageSize));
  $("exlog-total").textContent = "共 " + (data.total || 0) + " 条";
  $("exlog-cur").textContent = data.page + " / " + pages;
  $("exlog-prev").disabled = data.page <= 1;
  $("exlog-next").disabled = data.page >= pages;
}

/* ---------- 统计卡片（与列表同一套筛选） ---------- */
async function loadExportLogSummary(){
  try{
    var q = exlogQuery().replace(/^\?page=\d+&page_size=\d+/, "");
    var s = await api("GET", EXLOG_API + "/logs/summary" + q);
    $("exlog-k-total").textContent = fmtNum(s.total || 0);
    $("exlog-k-success").textContent = fmtNum(s.success || 0);
    $("exlog-k-failed").textContent = fmtNum(s.failed || 0);
    $("exlog-k-running").textContent = fmtNum(s.running || 0);
    $("exlog-k-rows").textContent = fmtNum(s.rows_total || 0);
    $("exlog-k-avg").textContent = exlogDur(s.avg_duration_ms);
    $("exlog-k-max").textContent = exlogDur(s.max_duration_ms);
  }catch(e){
    /* 统计失败不阻断列表展示 */
  }
}

/* ---------- 单任务轮询（进行中任务实时进度，行内原地更新） ---------- */
function exlogPollTask(id){
  if(exlogState.poll[id]) return;
  var tick = async function(){
    try{
      var t = await api("GET", EXLOG_API + "/" + id);
      var row = document.querySelector("#tb-exlog tr[data-id='" + id + "']");
      if(t.status !== "pending" && t.status !== "running"){
        exlogStopPoll(id);
        /* 终态：整页刷新一次，拿到耗时 / 结果 / 错误信息与最新统计 */
        loadExportLog();
        return;
      }
      if(row) exlogPatchRow(row, t);
    }catch(e){
      exlogStopPoll(id);
    }
  };
  exlogState.poll[id] = { timer: setInterval(tick, 1500) };
}
/* 行内只更新「进度 / 状态 / 已处理」三格，不重绘整行（避免闪烁与滚动跳动） */
function exlogPatchRow(row, t){
  var prog = Math.max(0, Math.min(100, Number(t.progress || 0)));
  var cells = row.children;
  if(cells.length < 8) return;
  cells[6].innerHTML = '<div class="ex-bar" style="margin:0"><i style="width:' + prog + '%"></i></div>'
    + '<div class="cell-sub">' + (t.processed || 0) + " / " + (t.total || 0) + " 条（" + prog + "%）</div>";
  cells[7].innerHTML = exlogStatusTag(t.status);
}
function exlogStopPoll(id){
  var p = exlogState.poll[id];
  if(p && p.timer) clearInterval(p.timer);
  delete exlogState.poll[id];
}
function exlogStopAllPoll(){
  Object.keys(exlogState.poll).forEach(exlogStopPoll);
}

/* ---------- 导出类型下拉（按权限，来自后端） ---------- */
async function exlogLoadTypes(){
  if(exlogState.typesLoaded) return;
  try{
    var types = await api("GET", EXLOG_API + "/types");
    var sel = $("exlog-type");
    (types || []).forEach(function(t){
      if(!t.allowed) return;
      var o = document.createElement("option");
      o.value = t.export_type;
      o.textContent = t.label;
      sel.appendChild(o);
    });
    exlogState.typesLoaded = true;
  }catch(e){ /* 下拉失败不阻断页面 */ }
}

/* ---------- 进页 / 离页 ---------- */
function exlogEnter(){
  exlogLoadTypes();
  loadExportLog();
}
function exlogLeave(){
  exlogStopAllPoll();
  if(exlogState.timer){ clearInterval(exlogState.timer); exlogState.timer = null; }
  var auto = $("exlog-auto");
  if(auto) auto.checked = false;
}

/* ---------- 事件绑定 ---------- */
(function(){
  var b;
  if((b = $("btn-exlog-refresh"))) b.onclick = function(){ loadExportLog(); };
  if((b = $("btn-exlog-search"))) b.onclick = function(){ exlogState.page = 1; loadExportLog(); };
  if((b = $("btn-exlog-reset"))) b.onclick = function(){
    $("exlog-status").value = "";
    $("exlog-type").value = "";
    $("exlog-username").value = "";
    $("exlog-start").value = "";
    $("exlog-end").value = "";
    exlogState.page = 1;
    loadExportLog();
  };
  if((b = $("exlog-prev"))) b.onclick = function(){
    if(exlogState.page > 1){ exlogState.page -= 1; loadExportLog(); }
  };
  if((b = $("exlog-next"))) b.onclick = function(){
    var pages = Math.max(1, Math.ceil(exlogState.total / exlogState.pageSize));
    if(exlogState.page < pages){ exlogState.page += 1; loadExportLog(); }
  };
  if((b = $("exlog-username"))) b.onkeydown = function(e){
    if(e.key === "Enter"){ exlogState.page = 1; loadExportLog(); }
  };
  if((b = $("exlog-auto"))) b.onchange = function(){
    if(this.checked){
      exlogState.timer = setInterval(loadExportLog, 5000);
    }else if(exlogState.timer){
      clearInterval(exlogState.timer);
      exlogState.timer = null;
    }
  };
})();
