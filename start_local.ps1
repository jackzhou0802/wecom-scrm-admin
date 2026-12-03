# 本地启动 wecom-admin
# - 读取上级目录 .kek_test 作为 SCRM_KEK
# - 不设置 DATABASE_URL：优先使用「系统管理→数据库连接」里启用的 MySQL（status=1）
# - 禁止依赖 SQLite 兜底；若未启用 MySQL 配置，启动后请检查 active_source
# 用法：在 wecom-admin 目录执行  .\start_local.ps1

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$KekFile = Join-Path (Split-Path -Parent $Root) ".kek_test"

if (-not (Test-Path -LiteralPath $KekFile)) {
    Write-Error "找不到 KEK 文件: $KekFile"
}

$env:SCRM_KEK = (Get-Content -LiteralPath $KekFile -Raw).Trim()
# 清除可能残留的 DATABASE_URL，避免盖住表内 MySQL 配置
Remove-Item Env:DATABASE_URL -ErrorAction SilentlyContinue
# 只同步该企微部门及其全部下级（组织架构 + 成员）
if (-not $env:SCRM_SYNC_ROOT_DEPT_ID) {
    $env:SCRM_SYNC_ROOT_DEPT_ID = "20003053"
}
if (-not $env:SCRM_ADMIN_PASSWORD) {
    $env:SCRM_ADMIN_PASSWORD = "ScrmAdmin2026!"
}
$env:HOST = if ($env:HOST) { $env:HOST } else { "127.0.0.1" }
$env:PORT = if ($env:PORT) { $env:PORT } else { "8000" }

Set-Location -LiteralPath $Root
Write-Host "SCRM_KEK loaded from $KekFile"
Write-Host "Listening http://$($env:HOST):$($env:PORT)/  (DB from system_db_config)"
python run.py
