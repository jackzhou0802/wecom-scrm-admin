# RELEASE 2026-11-30 1722 — 操作日志明细门店分类/筛选 + 类型下拉联动 + 预警加载修复

## 背景

用户反馈三项问题（操作明细页）：
1. 明细列表需要增加门店分类列，并支持按员工归属门店筛选
2. 操作类型下拉选项没有联动值（从未填充过数据）
3. 操作预警页加载失败（空参 422）

## 根因

| 问题 | 根因 |
| --- | --- |
| 422 | JS 传 `status=`/`level=` 空串，FastAPI Query `pattern` 校验拒绝空串 |
| 类型下拉无值 | `/types` 接口存在但前端从未调用填充 |
| 门店列/筛选缺失 | 后端 /detail 无 store_dept_id 参数；前端无下拉与列 |

## 改动清单（5 文件）

- `app/routers/oper_log.py`
  - `status/level` Query pattern 改 `^(|pending|done)$` / `^(|high|mid)$` 放行空串
  - `/detail` 新增 `store_dept_id`；守卫逻辑按门店收敛成员集（`IN` 查询而非全表拉成员）；响应加 `store_names`
  - 新增 `GET /store-options`（权限 `wecom:operlog:read`，复用 stats 的 `_member_store_ids_cached` + `_store_names`）
- `static/js/admin.js`
  - `fillOperDetailOptions` 填充门店下拉（/store-options）+ 类型下拉（/types，修问题 2）
  - `_operDetailFilterQuery` 空值省略（双保险防 422）
  - 明细行渲染加门店列；`operDetailReset` 清门店下拉
  - 修复 `$("#oa-kpis")` → `$("oa-kpis")`（`$()` 按裸 id 查找，`#` 前缀致 KPI 不更新）
  - 两处预警加载空值不发参数
- `static/index.html` 明细筛选区加门店下拉、表头加门店列（colspan 5→6）、版本 `20261130q` → `20261130r`
- `tests/test_w20_operlog_store_filter.py` 新增 18 项
- `tests/test_w16_oper_log_api.py` 直调补 `store_dept_id=None`（Query FieldInfo 恒真值陷阱）

## 测试

- W20 18/18 PASS（422 修复、store-options、detail 门店筛选/守卫/守卫列）
- W16 回归 36/36、W18 回归 15/15
- QA 库：`wecom_admin_qa_roleperm`（曾被未知 0011 版本污染，已手动逐表 DROP + alembic upgrade head 干净重建）

## 发布

- 分支 `feat/operlog-store-filter` @ 9cfda09
- 发布目录 `releases/20261130-1722`（5 文件 md5 与本地一致）
- 切换前预检：等 17:19 定时客户增量 #1019 running 结束后切 symlink + 重启
- 无迁移

## 回滚

切回 `releases/20261130-1643` + 重启（需授权）。

## 发布记录

- 2026-11-30 17:30 用户明确授权「停止服务直接发布」（跳过等待 #1019 完成）。
- 切 `current → releases/20261130-1722` + `systemctl restart wecom-admin`，服务 active。
- 被打断的定时增量 #1019 由系统恢复标记为 failed（2702/3858 已落库、fail=0），剩余部分由下个 30 分钟定时增量自动补齐，无需手工续跑。
- 线上冒烟（admin 登录）：
  1. `/oper-log/detail?status=&level=` 空参 → 200（422 修复生效）
  2. `/oper-log/alerts?status=` 空参 → 200（预警加载修复生效）
  3. `/types` → 4777 条聚合，前端类型下拉有数据源
  4. `/store-options` → 全部门店清单返回
  5. `/detail?store_dept_id=136` → 成都宝悦 522 条；`store_dept_id=318` → 成都宝创 184 条，`store_name` 字段正确回填（注：实现复用 `store_name` 键，无独立 `store_names` 键，前端列渲染即该字段）
  6. `/alert-rules` → 200
  7. 前端入口版本 20261130r 生效

