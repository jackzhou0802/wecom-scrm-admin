/* ================================================================
   企微接入配置页（自 config.html 迁移为管理壳内页）
   逻辑与阶段一垂直切片一致：保存 / 测试连通 / 密钥轮换 / 审计分页
   ================================================================ */
"use strict";

var CONFIG_API = "/api/v1/wecom/config";
var configPageLoaded = false;
var histPage = 1, histPageSize = 10, histTotalPages = 1;

var ACTION_LABEL = { save: "保存配置", rotate: "密钥轮换", disable: "灰度停用", test: "连通性测试" };
var TYPE_LABEL = { contact: "通讯录同步", app: "自建应用", all: "全部" };

function cfgShowAlert(el, type, msg, keep){
  el.className = "alert " + type;
  el.style.display = "block";
  el.textContent = msg;
  if(!keep) setTimeout(function(){ el.style.display = "none"; }, 6000);
}

function toggleEye(inputId, eyeId){
  var inp = $(inputId);
  inp.type = (inp.type === "password") ? "text" : "password";
  $(eyeId).style.color = (inp.type === "text") ? "var(--primary)" : "";
}

/* ---------- 页面加载：读取当前配置 ---------- */
async function loadConfig(){
  try{
    // 必须走带 Bearer 的 api()，裸 fetch 会 401，导致「已配置」占位不回显、误判首次必填
    var data = await api("GET", CONFIG_API + "/");
    if(data.config){
      $("cfg-corpid").value = data.config.corp_id || "";
      $("cfg-agentid").value = data.config.agent_id || "";
      $("cfg-remark").value = data.config.remark || "";
      if(data.config.app_secret_masked)
        $("cfg-secret2").placeholder = "已配置（" + data.config.app_secret_masked + "），留空保留原值";
      if(data.config.contact_secret_masked)
        $("cfg-secret1").placeholder = "已配置（" + data.config.contact_secret_masked + "），留空保留原值";
      if(data.config.callback_token_masked)
        $("cfg-cbtoken").placeholder = "已配置（" + data.config.callback_token_masked + "），留空保留原值";
      if(data.config.callback_aes_key_masked)
        $("cfg-cbaeskey").placeholder = "已配置（" + data.config.callback_aes_key_masked + "），留空保留原值";
    }
  }catch(e){
    cfgShowAlert($("save-result"), "error", "读取配置失败：" + e.message);
  }
}

/* ---------- 保存配置 ---------- */
async function saveConfig(){
  var corpId = $("cfg-corpid").value.trim();
  if(!corpId){ cfgShowAlert($("save-result"), "error", "请填写企业 CorpID"); return; }
  var appSecret = ($("cfg-secret2").value || "").trim();
  var dirSecret = ($("cfg-secret1").value || "").trim();
  var appAlready = ($("cfg-secret2").placeholder || "").indexOf("已配置") === 0;
  if(!appSecret && !appAlready && !dirSecret){
    cfgShowAlert($("save-result"), "error", "首次配置必须填写自建应用 Secret"); return;
  }
  var body = {
    corp_id: corpId,
    contact_secret: dirSecret || null,
    app_secret: appSecret || null,
    callback_token: $("cfg-cbtoken").value || null,
    callback_aes_key: $("cfg-cbaeskey").value || null,
    agent_id: $("cfg-agentid").value.trim() || null,
    remark: $("cfg-remark").value.trim() || null
  };
  btnLoading($("btn-save"), true, "保存中...");
  try{
    var data = await api("POST", CONFIG_API + "/", body);
    cfgShowAlert($("save-result"), "success", "配置已保存（密钥已加密落库）", true);
    $("cfg-secret1").value = ""; $("cfg-secret2").value = "";
    $("cfg-cbtoken").value = ""; $("cfg-cbaeskey").value = "";
    if(data.app_secret_masked) $("cfg-secret2").placeholder = "已配置（" + data.app_secret_masked + "），留空保留原值";
    if(data.contact_secret_masked) $("cfg-secret1").placeholder = "已配置（" + data.contact_secret_masked + "），留空保留原值";
    if(data.callback_token_masked) $("cfg-cbtoken").placeholder = "已配置（" + data.callback_token_masked + "），留空保留原值";
    if(data.callback_aes_key_masked) $("cfg-cbaeskey").placeholder = "已配置（" + data.callback_aes_key_masked + "），留空保留原值";
    loadHistory();
  }catch(e){
    cfgShowAlert($("save-result"), "error", "保存失败：" + e.message);
  }finally{
    btnLoading($("btn-save"), false, "保存配置");
  }
}

/* ---------- 测试连通 ---------- */
async function testConnection(){
  btnLoading($("btn-testconn"), true, "测试中...");
  $("conn-box").classList.add("show");
  $("conn-items").innerHTML = '<div class="conn-item"><span class="st skip">…</span><span class="nm">正在调用企微 gettoken</span><span class="msg">请稍候（超时 10s）</span></div>';
  $("conn-total").textContent = "";
  var body = {
    corp_id: $("cfg-corpid").value.trim() || null,
    contact_secret: $("cfg-secret1").value || null,
    app_secret: $("cfg-secret2").value || null
  };
  try{
    var data = await api("POST", CONFIG_API + "/test-connection", body);
    var html = "";
    data.items.forEach(function(it){
      var cls = it.skipped ? "skip" : (it.success ? "ok" : "bad");
      var mark = it.skipped ? "–" : (it.success ? "✓" : "✕");
      var detail = it.skipped ? it.errmsg : ("errcode=" + (it.errcode === null ? "-" : it.errcode) + " · " + it.errmsg);
      html += '<div class="conn-item"><span class="st ' + cls + '">' + mark + '</span>'
           +  '<span class="nm">' + esc(it.name) + '</span>'
           +  '<span class="msg">' + esc(detail) + '</span>'
           +  '<span class="ms">' + (it.skipped ? "-" : it.elapsed_ms + " ms") + '</span></div>';
    });
    $("conn-items").innerHTML = html;
    var tested = data.items.filter(function(i){ return !i.skipped; });
    var okCnt = tested.filter(function(i){ return i.success; }).length;
    $("conn-total").textContent = "总耗时 " + data.total_elapsed_ms + " ms · 通过 " + okCnt + "/" + tested.length
      + "（corp_id=" + data.corp_id + "）";
    loadHistory();
  }catch(e){
    $("conn-items").innerHTML = '<div class="conn-item"><span class="st bad">✕</span><span class="nm">测试失败</span><span class="msg">' + esc(e.message) + '</span></div>';
  }finally{
    btnLoading($("btn-testconn"), false, "测试连通");
  }
}

/* ---------- 密钥轮换 ---------- */
function confirmRotate(){
  var type = $("rot-type").value;
  var secret = $("rot-secret").value;
  if(!secret){ cfgShowAlert($("rot-result"), "error", "请填写新 Secret"); return; }
  var typeName = type === "contact" ? "通讯录同步 Secret" : "自建应用 Secret";
  $("rot-confirm-text").textContent = "即将轮换「" + typeName + "」：新密钥保存后立即启用，旧密钥置为灰度停用（保留可回溯），并写入审计记录。此操作立即生效，确认继续？";
  openModal("rot-mask");
}

async function doRotate(){
  closeModal("rot-mask");
  var body = {
    secret_type: $("rot-type").value,
    new_secret: $("rot-secret").value,
    remark: $("rot-remark").value.trim() || null
  };
  btnLoading($("btn-rotate"), true, "轮换中...");
  try{
    var data = await api("POST", CONFIG_API + "/rotate", body);
    cfgShowAlert($("rot-result"), "success",
      "轮换成功：新配置 #" + data.config.id + " 已启用，旧配置 #" + data.old_config_id + " 灰度保留", true);
    $("rot-secret").value = ""; $("rot-remark").value = "";
    loadHistory();
  }catch(e){
    cfgShowAlert($("rot-result"), "error", "轮换失败：" + e.message);
  }finally{
    btnLoading($("btn-rotate"), false, "执行轮换");
  }
}

/* ---------- 审计记录 ---------- */
async function loadHistory(p){
  if(p !== undefined) histPage = p;
  try{
    var data = await api("GET", CONFIG_API + "/history?page=" + histPage + "&page_size=" + histPageSize);
    histTotalPages = Math.max(1, Math.ceil(data.total / histPageSize));
    if(histPage > histTotalPages) histPage = histTotalPages;
    $("pg-total").textContent = "共 " + data.total + " 条";
    $("pg-cur").textContent = histPage + " / " + histTotalPages;
    $("pg-prev").disabled = histPage <= 1;
    $("pg-next").disabled = histPage >= histTotalPages;
    var tb = $("tb-history");
    if(!data.items.length){
      tb.innerHTML = '<tr><td colspan="6"><div class="empty">暂无记录</div></td></tr>';
      return;
    }
    tb.innerHTML = data.items.map(function(it){
      var tag = it.result === "success" ? "success" : "danger";
      return "<tr><td>" + fmtTime(it.create_time) + "</td>"
           + "<td>" + (ACTION_LABEL[it.action] || esc(it.action)) + "</td>"
           + "<td>" + (TYPE_LABEL[it.secret_type] || esc(it.secret_type)) + "</td>"
           + "<td>" + esc(it.operator) + "</td>"
           + "<td><span class='tag " + tag + "'>" + (it.result === "success" ? "成功" : "失败") + "</span></td>"
           + "<td>" + (it.remark ? esc(it.remark) : "-") + "</td></tr>";
    }).join("");
  }catch(e){
    $("tb-history").innerHTML = '<tr><td colspan="6"><div class="empty">加载失败：' + esc(e.message) + '</div></td></tr>';
  }
}

function changeHistoryPage(delta){
  var target = histPage + delta;
  if(target < 1 || target > histTotalPages) return;
  loadHistory(target);
}

/* ---------- 初始化（首次切入配置页时执行） ---------- */
function initConfigPage(){
  loadConfig();
  loadHistory(1);
  $("btn-save").onclick = saveConfig;
  $("btn-testconn").onclick = testConnection;
  $("btn-rotate").onclick = confirmRotate;
  $("btn-rotate-ok").onclick = doRotate;
  $("pg-prev").onclick = function(){ changeHistoryPage(-1); };
  $("pg-next").onclick = function(){ changeHistoryPage(1); };
}
