/* ==================== 异步导出中心（feat/async-export-center，2026-12-08） ====================
   职责边界（严格）：
   - 前端**只收集筛选条件**并提交后端，绝不拉取/拼接/加工任何明细数据
   - 展示：待导出数据范围（预览行数）、任务状态、进度条、失败原因、下载入口
   - 进度经 GET /exports/{id} 轮询（running 时 1.5s，success/failed 停轮询）
   - 改造前 6 处「前端循环分页拉取 + 内存 concat + 前端拼 CSV/Excel + Blob 下载」
     全部改为「提交任务 → 后端异步生成 → 点下载」，彻底消除页面卡顿/卡死

   依赖（由 admin.js 提供，须在其后加载）：api()、$()、showMsg()、esc()、closeModal() */
var EXPORT_API = "/api/v1/wecom/exports";

/* 任务状态展示口径 */
var EXPORT_STATUS_LABEL = {
  pending: "排队中", running: "生成中", success: "已完成", failed: "失败", expired: "文件已过期"
};
var EXPORT_STATUS_CLS = {
  pending: "info", running: "primary", success: "success", failed: "danger", expired: "warning"
};

/* 轮询注册表：task_id → { timer, onDone } */
var __exportPoll = {};

/* ---------- 工具 ---------- */
function exportSizeText(bytes){
  var n = Number(bytes || 0);
  if(n < 1024) return n + " B";
  if(n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
  return (n / 1024 / 1024).toFixed(1) + " MB";
}

function exportStatusTag(status){
  var label = EXPORT_STATUS_LABEL[status] || status;
  var cls = EXPORT_STATUS_CLS[status] || "info";
  return '<span class="tag ' + cls + '">' + esc(label) + "</span>";
}

/* 提交前先预览范围：返回 {total, exceeded, max_rows, headers} */
async function exportPreview(exportType, params){
  return api("POST", EXPORT_API + "/preview", { export_type: exportType, params: params || {} });
}

/* 提交导出任务：返回任务对象（status=pending/running） */
async function exportSubmit(exportType, params){
  return api("POST", EXPORT_API, { export_type: exportType, params: params || {} });
}

/* ---------- 统一入口：预览 → 确认 → 提交 → 打开任务面板 ---------- */
async function startExport(exportType, params, opts){
  opts = opts || {};
  var label = opts.label || exportType;
  try{
    var pv = await exportPreview(exportType, params);
    if(!pv.total){
      showMsg("当前筛选条件下无可导出的数据", "error");
      return null;
    }
    if(pv.exceeded){
      showMsg("待导出 " + pv.total + " 条，超过单次上限 " + pv.max_rows + " 条，请缩小筛选范围", "error");
      return null;
    }
    /* 范围确认：大批量时明确告知行数，避免误操作 */
    var tip = "将导出「" + pv.export_label + "」共 " + pv.total + " 条数据。\n"
      + "导出在后台执行，页面可继续使用，完成后在此面板下载。";
    if(!confirm(tip)) return null;

    var task = await exportSubmit(exportType, params);
    showMsg("导出任务已提交（" + pv.total + " 条），正在后台生成…", "success");
    openExportPanel();
    await refreshExportList();
    if(task && task.id) pollExportTask(task.id);
    return task;
  }catch(e){
    showMsg("导出提交失败：" + (e && e.message ? e.message : "未知错误"), "error");
    return null;
  }
}

/* ---------- 下载：先换一次性票据，再走浏览器原生下载 ----------
   为什么不能直接 <a href="/download">：会话 token 在 sessionStorage、只经
   Authorization 头发送，而浏览器导航请求不带自定义头 → 必然 401。
   票据 60s 有效、一次性、绑定「本人 + 本任务」；下载仍由浏览器流式落盘，
   不把文件读进前端内存（43 万行 / 74MB 也不会卡页面）。 */
async function exportDownload(taskId){
  try{
    var r = await api("POST", EXPORT_API + "/" + taskId + "/download-ticket", {});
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

/* ---------- 轮询 ---------- */
function pollExportTask(taskId){
  if(__exportPoll[taskId]) return;
  var tick = async function(){
    try{
      var t = await api("GET", EXPORT_API + "/" + taskId);
      renderExportRow(t);
      if(t.status === "success"){
        stopExportPoll(taskId);
        showMsg("「" + t.export_label + "」导出完成（" + t.total + " 条，" + exportSizeText(t.file_size) + "），可点击下载", "success");
        refreshExportList();
      }else if(t.status === "failed"){
        stopExportPoll(taskId);
        showMsg("导出失败：" + (t.error_msg || "未知原因"), "error");
        refreshExportList();
      }else if(t.status === "expired"){
        stopExportPoll(taskId);
        refreshExportList();
      }
    }catch(e){
      /* 轮询失败不打断页面：任务仍在后台跑，下次刷新列表即可看到终态 */
      stopExportPoll(taskId);
    }
  };
  __exportPoll[taskId] = { timer: setInterval(tick, 1500), busy: false };
  tick();
}

function stopExportPoll(taskId){
  var p = __exportPoll[taskId];
  if(p && p.timer){ clearInterval(p.timer); }
  delete __exportPoll[taskId];
}

/* ---------- 任务面板 ---------- */
function openExportPanel(){
  var m = $("m-export-center");
  if(!m) return;
  m.classList.add("open");
  refreshExportList();
}

async function refreshExportList(){
  var body = $("export-list-body");
  if(!body) return;
  try{
    var data = await api("GET", EXPORT_API + "?limit=20");
    var items = data.items || [];
    if(!items.length){
      body.innerHTML = '<div class="empty">暂无导出任务</div>';
      return;
    }
    body.innerHTML = items.map(renderExportRowHtml).join("");
    /* 仍在执行的任务续上轮询（面板重开/刷新后不丢进度） */
    items.forEach(function(t){
      if(t.status === "pending" || t.status === "running") pollExportTask(t.id);
    });
  }catch(e){
    body.innerHTML = '<div class="empty">加载失败：' + esc(e.message) + "</div>";
  }
}

function renderExportRowHtml(t){
  var prog = Math.max(0, Math.min(100, Number(t.progress || 0)));
  var action = "";
  if(t.status === "success" && t.downloadable){
    /* 下载必须先换票据：浏览器原生导航（target=_blank）不会带 Authorization 头，
       直接链 /download 必然 401（2026-12-14 线上缺陷）。见 exportDownload()。 */
    action = '<button class="btn btn-primary" onclick="exportDownload(' + t.id + ')">下载</button>';
  }else if(t.status === "failed" || t.status === "expired"){
    action = '<span class="cell-sub">' + esc(t.status === "failed" ? (t.error_msg || "导出失败") : "文件已过期，请重新导出") + "</span>";
  }else{
    action = '<span class="cell-sub">' + (t.processed || 0) + " / " + (t.total || 0) + " 条</span>";
  }
  return '<div class="ex-row" id="ex-row-' + t.id + '">'
    + '<div class="ex-main">'
      + '<div class="ex-title">' + esc(t.export_label || t.export_type) + " " + exportStatusTag(t.status) + "</div>"
      + '<div class="ex-meta">' + esc(t.file_name || "") + (t.file_size ? " · " + exportSizeText(t.file_size) : "")
        + (t.create_time ? " · " + esc(String(t.create_time).slice(0, 19).replace("T", " ")) : "") + "</div>"
      + '<div class="ex-bar"><i style="width:' + prog + '%"></i></div>'
    + "</div>"
    + '<div class="ex-act">' + action
      + '<button class="btn tbtn-link" onclick="removeExportTask(' + t.id + ')">删除</button>'
    + "</div>"
  + "</div>";
}

function renderExportRow(t){
  var row = $("ex-row-" + t.id);
  if(!row){
    /* 列表里还没有该行（如面板未打开时提交的任务）：整体刷新一次 */
    if($("m-export-center") && $("m-export-center").classList.contains("open")) refreshExportList();
    return;
  }
  var wrap = document.createElement("div");
  wrap.innerHTML = renderExportRowHtml(t);
  row.parentNode.replaceChild(wrap.firstChild, row);
}

async function removeExportTask(taskId){
  try{
    await api("DELETE", EXPORT_API + "/" + taskId);
    stopExportPoll(taskId);
    refreshExportList();
  }catch(e){
    showMsg("删除失败：" + e.message, "error");
  }
}

/* ==================== 各页面导出接入（只传筛选条件） ==================== */

/* 客户列表：按当前筛选导出（改造前是 6200 次循环分页 + 前端拼 CSV） */
function exportCustomersByFilter(){
  var params = {};
  var kw = $("cust-kw").value.trim();
  if(kw) params.keyword = kw;
  var fu = $("cust-follow").value;
  if(fu) params.follow_userid = fu;
  var st = $("cust-store").value;
  if(st) params.store_dept_id = parseInt(st, 10);
  var tg = $("cust-tag").value;
  if(tg) params.tag_id = tg;
  var fs = $("cust-state").value;
  if(fs !== "") params.follow_state = fs;
  var aw = $("cust-addway").value;
  if(aw !== "") params.add_way = parseInt(aw, 10);
  var d1 = $("cust-date-start").value;
  if(d1) params.add_time_start = d1;
  var d2 = $("cust-date-end").value;
  if(d2) params.add_time_end = d2;
  return startExport("customers", params, { label: "客户列表" });
}

/* 流失明细：按当前筛选导出（改造前 lossExportExcel，1 万行上限） */
function exportLossDetail(){
  var params = {};
  var q = (typeof _lossDetailQuery === "function") ? _lossDetailQuery() : "";
  q.replace(/^\?/, "").split("&").forEach(function(kv){
    if(!kv) return;
    var p = kv.split("=");
    var k = decodeURIComponent(p[0]), v = decodeURIComponent(p[1] || "");
    if(v !== "") params[k] = v;
  });
  return startExport("loss_detail", params, { label: "客户流失明细" });
}

/* 门店看板：成员排行 / 群主排行 / 流失明细（改造前 storeExportCsv 循环拉页） */
function exportStoreBoard(kind){
  if(typeof curStoreDeptId === "undefined" || curStoreDeptId == null){
    showMsg("请先选择门店", "error");
    return Promise.resolve(null);
  }
  var range = (typeof storeRange !== "undefined" && storeRange) ? storeRange : null;
  var params = { store_dept_id: curStoreDeptId };
  if(range && range.start){ params.start_date = range.start; params.end_date = range.end; }
  if(kind === "rank"){
    if(typeof storeRank !== "undefined" && storeRank){
      params.order_by = storeRank.order;
      params.order_dir = storeRank.dir;
    }
    return startExport("member_rank", params, { label: "成员排行" });
  }
  if(kind === "owner"){
    if(typeof storeOwner !== "undefined" && storeOwner) params.order_by = storeOwner.order;
    return startExport("group_owner_rank", params, { label: "群主排行" });
  }
  /* loss：门店流失明细（日期区间走 loss_date_*） */
  var lp = { store_dept_id: curStoreDeptId };
  if(range && range.start){ lp.loss_date_start = range.start; lp.loss_date_end = range.end; }
  if(typeof storeLossFilterQuery === "function"){
    storeLossFilterQuery().replace(/^\?/, "").split("&").forEach(function(kv){
      if(!kv) return;
      var p = kv.split("=");
      var k = decodeURIComponent(p[0]), v = decodeURIComponent(p[1] || "");
      if(v !== "") lp[k] = v;
    });
  }
  return startExport("loss_detail", lp, { label: "客户流失明细" });
}

/* 操作日志明细（改造前 operExportCsv，5000 行上限） */
function exportOperLog(){
  var params = {};
  var q = "";
  if(typeof _operRangeQuery === "function") q += _operRangeQuery();
  if(typeof _operStoreQuery === "function") q += _operStoreQuery();
  if(typeof _operDetailFilterQuery === "function") q += _operDetailFilterQuery();
  q.replace(/^\?/, "").split("&").forEach(function(kv){
    if(!kv) return;
    var p = kv.split("=");
    var k = decodeURIComponent(p[0]), v = decodeURIComponent(p[1] || "");
    if(v !== "") params[k] = v;
  });
  return startExport("oper_log", params, { label: "操作明细" });
}

/* 朋友圈门店日报（改造前 msdExportCsv，5000 行上限） */
function exportMomentStoreDaily(){
  var params = {};
  if(typeof msdRangeFromMode === "function"){
    var r = msdRangeFromMode();
    params.start_date = r.start;
    params.end_date = r.end;
  }
  var sel = $("msd-store");
  if(sel && sel.value) params.store_dept_id = parseInt(sel.value, 10);
  return startExport("moment_store_daily", params, { label: "朋友圈门店日报" });
}
