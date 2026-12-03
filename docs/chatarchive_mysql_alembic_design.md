# 企微 SCRM · 会话存档 MySQL + Alembic 增量设计

> 依据：
> - 现有后端 `D:/WorkBuddy/SCRM监控台/wecom-admin/`（Python FastAPI + SQLAlchemy 2.0，28 张表，`app/models.py`）。
> - 会话存档后端任务分解 `docs/chatarchive_backend_tasks.md`（11 文件清单、T01–T04、12 条共享知识、解密口径）。
> - 用户最新决策：① 技术栈不变（FastAPI，模块化）；② 整体 SQLite → MySQL；③ 用 Alembic 做版本化迁移；④ 存量 SQLite 数据可重建（不做数据搬运，重点是「全新 MySQL 库 schema 建立 + 后续版本化演进」）。
>
> 本设计为**叠加 MySQL + Alembic 这一层的增量设计**，并在 §3 给出「T00 + T01–T04」的**整合后完整任务分解清单**（完整重述，取代旧文档 §6 的 T01–T04 任务表）。

---

## 0. 结论摘要（TL;DR）

| # | 结论 | 说明 |
|---|---|---|
| 1 | **Alembic 作为 schema 唯一事实来源** | 生产/MySQL 一律 `alembic upgrade head` 建库演进；`create_all` 仅保留给 SQLite 本地开发兜底 |
| 2 | **create_all 与 Alembic 按「方言」分流，非按「来源」** | `init_tables()` 改判 `DATABASE_URL.startswith("sqlite")`：SQLite 沿用 create_all，MySQL 一律跳过 create_all（见 §1.3） |
| 3 | **首个基线用 autogenerate 生成 + 人工 review** | 28 张表手写成本高且易错；autogenerate 捕获 comment/索引/唯一约束/server_default；必须**对 MySQL** 生成（见 §1.4） |
| 4 | **⚠️ 关键前置修复：`server_default=func.now()` 必须改为 `text("CURRENT_TIMESTAMP")`** | 实测 SQLAlchemy 2.0.36 在 MySQL 下把 `func.now()` 编译为 `DEFAULT now()`，**非法 MySQL DDL**；改后 SQLite/MySQL 双向兼容（见 §2.4） |
| 5 | **会话存档 6 表 = 追加第 2 个 migration** | 与基线分离，天然形成版本历史（见 §1.5） |
| 6 | **Alembic 复用 `app.db._resolve_database_url()`** | 连接串单一来源，杜绝两套解析不一致；同步 engine（pymysql 同步驱动）（见 §1.6） |
| 7 | **MySQL 索引名是「表内唯一」而非「全局唯一」** | 现有 `idx_/uk_` 表前缀命名**无需为 MySQL 调整**；本仓库无 `ForeignKey`，不存在 schema 级约束名撞名风险（见 §2.7，纠正 team-lead 前提） |
| 8 | 新增依赖仅 `alembic` | `alembic==1.14.0`（SQLAlchemy 2.0 兼容），Mako 为传递依赖自动装（见 §1.7） |

---

## 一、Alembic 引入方案

### 1.1 总体策略

**Alembic 是 MySQL 下唯一的建表/演进入口**；`Base.metadata.create_all` 降级为「SQLite 本地开发 + 单测内存库」的兜底。理由：

- 项目当前 `db.py` 已写明「原型期用 create_all，接入 Alembic 后由迁移接管」，方向一致。
- `create_all` 只能「建新表 + 建新索引」，不能安全地改列/删列/加约束，历史包袱已靠 `_ensure_added_columns` / `_ensure_added_indexes` 打补丁；切到 Alembic 后这些补丁在 MySQL 下彻底退役。
- 双轨并存（create_all + Alembic 同时跑同一库）会造成「库内实际 schema 与 `alembic_version` 版本号脱节」，是最大风险源，必须消灭。

### 1.2 文件清单（Alembic 层新增/修改）

相对路径以 `wecom-admin/` 为根。

| # | 文件 | 类型 | 职责 |
|---|---|---|---|
| 1 | `alembic.ini` | 新建 | Alembic 全局配置：`script_location = migrations`、`prepend_sys_path = .`、`sqlalchemy.url` 留占位（由 env.py 覆写） |
| 2 | `migrations/env.py` | 新建 | 迁移运行入口：复用 `_resolve_database_url()` + `target_metadata = Base.metadata`，同步 engine |
| 3 | `migrations/script.py.mako` | 新建 | migration 文件模板（`alembic init` 生成的标准模板即可，基本不改） |
| 4 | `migrations/versions/xxxx_baseline_w1_w10_28_tables.py` | 新建 | 基线 migration（28 张现有表），autogenerate 生成 + 人工 review |
| 5 | `migrations/versions/yyyy_chatarchive_6_tables.py` | 新建 | 会话存档 6 张新表 migration（T01 阶段生成） |
| 6 | `requirements.txt` | 修改 | 追加 `alembic==1.14.0` |
| 7 | `app/models.py` | 修改 | ① `server_default=func.now()` → `text("CURRENT_TIMESTAMP")`（46 处，前置修复）；② T01 阶段新增 6 模型 |
| 8 | `app/db.py` | 修改 | `init_tables()` 改判方言，MySQL 禁用 create_all（见 §1.3） |

> 生成方式：在项目根执行 `alembic init migrations` 会自动产出 `alembic.ini` + `migrations/env.py` + `migrations/script.py.mako` + `migrations/versions/`，随后按本设计改造 `env.py` / `alembic.ini`。

### 1.3 `create_all` 与 Alembic 的关系（`init_tables` 改造）

**决策：按「方言」分流，不按「DB_SOURCE 来源」分流。**

```python
def init_tables() -> None:
    """建表入口：MySQL 由 Alembic 接管（不 create_all），SQLite 沿用 create_all 兜底。"""
    from app import models  # noqa: F401  确保模型注册

    if not DATABASE_URL.startswith("sqlite"):
        # MySQL：schema 只由 alembic upgrade head 建立，启动仅做存在性校验（不建表）
        _verify_alembic_schema()
        return

    # SQLite（本地兜底 / env 注入的测试库）：保留既有行为，开箱即用
    Base.metadata.create_all(bind=engine)
    _ensure_added_columns()
    _ensure_added_indexes()


def _verify_alembic_schema() -> None:
    """MySQL 启动校验：alembic_version 表存在即视为已由迁移接管；缺失告警不阻断。"""
    from sqlalchemy import inspect
    try:
        insp = inspect(engine)
        if insp.has_table("alembic_version"):
            logger.info("已检测到 alembic_version，schema 由 Alembic 管理")
        else:
            logger.warning(
                "MySQL 库未检测到 alembic_version，请先执行 `alembic upgrade head` 建立 schema"
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Alembic 版本表校验失败（%s），请确认已执行迁移", type(exc).__name__)
```

**关键点与理由：**

1. **用 `DATABASE_URL.startswith("sqlite")` 判断，而非 `DB_SOURCE == "sqlite-fallback"`**：大量既有测试/工具会通过 env 注入 `DATABASE_URL=sqlite:///...`（此时 `DB_SOURCE == "env"`），若按来源判断会让这些 SQLite 测试库误走「跳过 create_all」分支而缺表。按方言判断后，**所有 SQLite 场景行为不变**，只有真 MySQL 才切到 Alembic。
2. **MySQL 下彻底不 create_all**，从根上消灭双轨冲突；「跑迁移」是明确的部署前置步骤。
3. **保留告警不阻断**，沿用现有 db.py 的防御口径（`_load_active_db_url_from_table` 失败也是告警回退，不阻断启动），避免「迁移遗漏」直接砸掉服务；生产部署文档中把 `alembic upgrade head` 定为强制前置。
4. `run_event_worker.py:87` 也调用 `init_tables()`，本次改造是**中心化**的，worker 自动获得同样行为，无需单独改。

### 1.4 首个基线迁移（baseline）如何生成

**建议：autogenerate 生成 + 人工 review，且必须对 MySQL 生成。** 理由：

- 28 张表、上百列、几十个索引/唯一约束/comment，手写极易漏/错，且无 comment、server_default 细节人工难以逐一写对。
- autogenerate 从 `Base.metadata` 直接抽取，能完整还原列类型、`nullable`、`server_default`、`comment`、`UniqueConstraint(name=...)`、`Index(name=...)`。
- **必须把 `DATABASE_URL` 指向 MySQL 再 autogenerate**，否则：
  - 对 SQLite 生成时 `BigIntPK` 的 `with_variant(Integer, "sqlite")` 会渲染成 `Integer`（而非 `BIGINT`）；
  - `server_default` 的方言编译也会偏离 MySQL 语义。
  - 结论：**baseline 的生成目标库 = MySQL，一次到位**。

生成步骤（工程师执行）：

```bash
cd wecom-admin
python -m pip install alembic==1.14.0            # 或先写入 requirements.txt 再 pip install -r
alembic init migrations                          # 生成 alembic.ini + migrations/

# 改造 env.py（§1.6）与 alembic.ini（script_location/prepend_sys_path）
# 先完成 §2.4 的 server_default 修复（否则 baseline DDL 含 DEFAULT now() 非法）

export DATABASE_URL='mysql+pymysql://user:pwd@host:3306/scrm?charset=utf8mb4'
alembic revision --autogenerate -m "baseline: W1-W10 28 tables"
# 人工 review migrations/versions/xxxx_*.py：
#   - 确认无 sqlite 残留（BigIntPK 应为 sa.BigInteger()）
#   - server_default 应为 sa.text('CURRENT_TIMESTAMP')
#   - comment / 索引名 uk_*/idx_* 齐全
alembic upgrade head                              # 建 28 表 + alembic_version
```

> 存量 SQLite 数据「可重建」= 不需要 `scripts/migrate_sqlite_to_mysql.py` 的搬运路径；该脚本用 `create_all` 建目标库，与新决策冲突，见 §4 风险 #4。

### 1.5 会话存档 6 张新表如何纳入迁移

**追加第二个 migration**（不并入 baseline，保持版本历史清晰）：

```bash
# T01 在 app/models.py 新增 6 模型后
alembic revision --autogenerate -m "chatarchive: 6 tables"
alembic upgrade head                              # 34 表（28 + 6）
```

- 6 表：`wecom_chat_archive_config` / `wecom_chat_archive_member` / `wecom_chat_archive_msg` / `wecom_chat_archive_cursor` / `wecom_chat_archive_stat_daily` / `wecom_chat_archive_deadletter`。
- 字段/索引/`uk_ca_*` / `idx_ca_*` 命名严格沿用 `chatarchive_backend_tasks.md` §2.5。
- 本次 autogenerate 依然**对 MySQL** 跑。

### 1.6 `env.py` 关键点

1. **连接串单一来源**：`env.py` 不自己读 env、不硬编码，直接复用 `app.db` 的解析逻辑。

```python
# migrations/env.py 关键片段（骨架，非完整实现）
from logging.config import fileConfig
from sqlalchemy import create_engine, pool
from alembic import context

from app.db import Base, _resolve_database_url        # 复用同一解析入口
import app.models  # noqa: F401                        # 触发 28+6 模型注册

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

def run_migrations_offline():
    url, _source = _resolve_database_url()
    context.configure(url=url, target_metadata=target_metadata,
                      literal_binds=True, dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()

def run_migrations_online():
    url, _source = _resolve_database_url()
    # 同步 engine：pymysql 为同步驱动，Alembic 用同步即可（勿用 app 的 async 语义）
    connectable = create_engine(url, poolclass=pool.NullPool, future=True)
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()

if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
```

2. **同步 engine**：`pymysql` 是同步驱动，本项目 `app.db` 的 engine 也是同步的（`SessionLocal` 同步）。Alembic 用同步 `create_engine` 即可，**不要**引入 `aiomysql`/异步迁移。这里用 `pool.NullPool` 避免迁移进程常驻连接。
3. **`target_metadata = Base.metadata`**：必须 `import app.models` 把所有模型注册进 metadata，autogenerate 才能 diff 出全部表。
4. **`alembic.ini` 配置**：`script_location = migrations`；`prepend_sys_path = .`（保证 `import app` 可解析）；`sqlalchemy.url` 可留空/占位（env.py 每次运行时 `_resolve_database_url()` 覆写，避免 ini 里出现明文连接串）。
5. **命名约定（可选但推荐）**：给 `Base.metadata` 增加 `naming_convention`，让未来任何「未命名约束/索引」在 autogenerate 时有稳定名字，避免二次 autogenerate 出现「先 drop 后 add 同名约束」的抖动。当前 28+6 表所有 `UniqueConstraint`/`Index` 均已显式命名，本项非阻塞。

### 1.7 依赖

`requirements.txt` 追加（现有 `SQLAlchemy==2.0.36`、`PyMySQL==1.1.1` 已满足，无需动）：

```
alembic==1.14.0
```

- 版本建议：`alembic==1.14.0`（与 SQLAlchemy 2.0.36 完全兼容；`>=1.13.1,<1.15` 亦可）。
- `Mako` 是 Alembic 的传递依赖（渲染 `script.py.mako`），`pip install alembic` 自动安装，无需显式列出。

---

## 二、MySQL 兼容性检查（逐项核验结论）

> 本节结论均基于对 `app/models.py` 全文阅读 + 用本仓 SQLAlchemy 2.0.36 对 MySQL 方言做编译级实测。

### 2.1 现有 28 张表的类型映射（全部 OK）

| 现有类型 | MySQL 映射 | 结论 |
|---|---|---|
| `String(64/128/255/512)`、`String(4/8/16/32)` | `VARCHAR(n)` | OK。最大 `VARCHAR(512)` 在 utf8mb4 下 512×4=2048B，远低于行上限，且被索引列均 ≤128 |
| `Text` | `TEXT`（64KB） | OK。当前用途（密文元组 JSON、JSON 数组、规则快照、raw_body）均 < 64KB；若未来单条正文 >64KB 再升级 MEDIUMTEXT（见 §4 风险 #6） |
| `BigInteger` | `BIGINT` | OK |
| `Integer`（`Mapped[int]` 默认） | `INT` | OK |
| `DateTime` | `DATETIME` | OK（`server_default` 另见 §2.4） |
| `Numeric(6,2)`（wecom_stat_daily.reply_percentage） | `DECIMAL(6,2)` | OK |
| `Date`（wecom_stat_daily.stat_date、wecom_alert_record.hit_date） | `DATE` | OK |
| `Boolean`（wecom_msg_task.allow_select / risk_noted，`Mapped[bool]`） | `BOOL`→`TINYINT(1)` | OK。仅 Python 侧 `default=True/False`，无 server_default，ORM 写入 1/0 正常 |

**结论：现有 28 表类型在 MySQL 下均正常映射，无需改类型。**

### 2.2 `BigIntPK` 的 `with_variant(Integer, "sqlite")`（OK，无需改）

- 实测 MySQL 下编译为 `id BIGINT NOT NULL AUTO_INCREMENT`；SQLite 下为 `INTEGER PRIMARY KEY`（自增）。
- `with_variant` 只在 `sqlite` 方言替换，MySQL 侧仍是 `BIGINT`，**行为正确，无需调整**。

### 2.3 「非空列规避 SQLite NULL 唯一性陷阱」写法（682 / 808 / 858 行，保留，无需改）

涉及三处：

| 位置 | 列 | 现状 |
|---|---|---|
| `wecom_msg_send_detail`（约 702 行） | `target_key` | `nullable=False`，作为 `uk_msgdetail_target(msg_task_id, member_userid, target_key)` 唯一键一部分 |
| `wecom_alert_record`（约 831 行） | `dimension_key` | `nullable=False`，作为 `uk_rule_date_key(alert_rule_id, hit_date, dimension_key)` 一部分 |
| `wecom_transfer_record`（约 884–889 行） | `external_userid` / `chat_id` | `nullable=False, default=""` 空串占位 |

**结论：保留，无需调整。** 核验事实：

- MySQL 的 `UNIQUE` 索引**同样允许多个 NULL**（NULL 彼此不相等），与 SQLite 行为一致；这套「强制非空 + 确定性占位」的目的——让唯一键**真正生效去重**——在两种方言下理由完全相同。
- `default=""` 空串占位在 MySQL 下就是普通字符串值，行为一致。
- 因此该策略是**方言无关**的正确写法，不因迁 MySQL 而失效或需要放宽；反而更稳固（列本就 NOT NULL，不存在「未来改 nullable 后 MySQL 允许多 NULL 导致去重失效」的差异点——即便发生，也是两方言一致）。

### 2.4 ⚠️ `server_default=func.now()`（**必须修复，前置 blocker**）

**实测（SQLAlchemy 2.0.36 编译 MySQL 方言）：**

```
server_default=func.now()          →  DEFAULT now()          ← 非法 MySQL DDL
server_default=text("CURRENT_TIMESTAMP") → DEFAULT CURRENT_TIMESTAMP   ← 合法
```

- MySQL 的 `DEFAULT` 只接受字面量或 `CURRENT_TIMESTAMP`（8.0.13+ 才接受括号包裹的表达式 `DEFAULT (now())`，且**不带括号的 `DEFAULT now()` 在任何 MySQL 版本均非法**，报 `ERROR 1067 Invalid default value`）。
- 现有 `app/models.py` 中 **`server_default=func.now()` 共 46 处**（每张带审计字段的表 `create_time` + `update_time`，部分表仅 `create_time`）。
- **后果**：如果直接把现有 metadata 搬到 MySQL（无论 `create_all` 还是 baseline autogenerate 生成 `sa.text('now()')`），建表会直接失败。这是本次迁移**必须先解决**的硬阻塞项。

**修复方案（跨方言安全，已实测）：**

```python
# app/models.py 顶部
from sqlalchemy import text
NOW = text("CURRENT_TIMESTAMP")   # 替代 func.now() 作 server_default
```

把 46 处 `server_default=func.now()` 替换为 `server_default=NOW`。实测：
- MySQL → `CURRENT_TIMESTAMP` ✓
- SQLite → `CURRENT_TIMESTAMP` ✓（SQLite 同样接受 `DEFAULT CURRENT_TIMESTAMP`）

**关于 `onupdate=func.now()`（22 处）：无需改。** 它是客户端 SQL 表达式，非 DDL；UPDATE 语句里 MySQL 编译为 `now()`（合法），SQLite 编译为 `CURRENT_TIMESTAMP`（合法）。若未来要服务端 `ON UPDATE CURRENT_TIMESTAMP`，再改用 `server_onupdate=text("CURRENT_TIMESTAMP")`，本轮不需要。

### 2.5 `comment=` 参数（MySQL 支持，OK）

- 实测列级 `comment="名称"` → `COMMENT '名称'`；表级 `{"comment": "..."}` → `COMMENT='...'`。
- MySQL 5.5+ 支持表/列注释，MySQL 8 完全支持；SQLite 侧 SQLAlchemy 直接忽略 comment（无副作用）。**无需改。**

### 2.6 其他 SQLite 特有写法（grep 全量核验结论）

对 `app/` 与 `models.py` 做了 `PRAGMA / AUTOINCREMENT / AUTO_INCREMENT / sqlite_sequence / with_variant / JSONB / Enum( / VARCHAR / collation / engine= / InnoDB / ForeignKey / relationship(` 全量检索，结论：

| 项 | 结论 |
|---|---|
| `PRAGMA` | 仅 `db.py:217` 一条注释（`_ensure_added_columns` 的 inspector 缓存刷新说明），无实际 `PRAGMA` 执行语句，且在 MySQL 分支不触发 |
| `AUTOINCREMENT` / `sqlite_sequence` | 无 |
| `with_variant` | 仅 `BigIntPK` 一处（§2.2 已核，OK） |
| `JSONB` / `Enum(` / `VARCHAR` / `collation` / `engine=` / `InnoDB` | 业务模型均无（`Enum` 类型不存在；JSON 一律以 `Text` 存字符串） |
| `ForeignKey` / `relationship(` | **均无**。所有「关联 xxx.id」都是注释语义 + `BigInteger` 列，**无真实外键约束** |

**结论：除 `server_default=func.now()`（§2.4）外，无其他 SQLite 特有或 MySQL 不兼容写法。**

### 2.7 索引命名全局唯一性（**纠正前提：MySQL 索引名是表内唯一**）

- **MySQL 的普通索引名唯一性范围是「单张表内」，不是「库级全局」**；只有 `FOREIGN KEY` 约束名才是库级（schema）全局唯一。
- 本仓库 **无 `ForeignKey`**，故不存在 schema 级约束名撞名风险。
- 现有 `idx_*/uk_*` 带表前缀命名的**原始动机是 SQLite（其索引名是库级全局）**；迁 MySQL 后**无需为撞名问题调整**，保留前缀仍值得（可读性、监控工具识别、以及本地 SQLite dev 兜底路径继续兼容）。
- 会话存档 6 表沿用 `uk_ca_*/idx_ca_*` 前缀即可，与现有表无撞名风险；**不要**用方案 §4 里的裸名 `uk_member/uk_msgid`。

---

## 三、整合后的完整任务分解清单（T00 – T04）

> 本清单**完整重述**，取代 `chatarchive_backend_tasks.md` §6 的 T01–T04。核心差异：新增 T00（Alembic + MySQL 基线），且 T01 的「建 6 表」从 `init_tables()/create_all` 改为「生成 migration + `alembic upgrade head`」。

### 依赖关系总览

```
T00 基础设施（Alembic + MySQL 基线 + server_default 修复）
        ↓
T01 数据层基础（6 模型 + 迁移 + 权限 + 解密原语 + schema）
        ↓
T02 防腐层 + 行级权限 + 崩溃恢复
        ↓
T03 同步引擎 + 调度 + 主程序挂载
        ↓
T04 路由层
```

---

### T00 基础设施：Alembic 引入 + MySQL 基线迁移

- **文件**：`requirements.txt`、`alembic.ini`（新）、`migrations/env.py`（新）、`migrations/script.py.mako`（新）、`migrations/versions/<baseline>.py`（新，autogenerate）、`app/models.py`（改：server_default 修复）、`app/db.py`（改：init_tables 分流）
- **依赖**：无
- **优先级**：P0
- **要点**：
  1. `requirements.txt` 加 `alembic==1.14.0`。
  2. `alembic init migrations`，改造 `alembic.ini`（`script_location` / `prepend_sys_path=.`）与 `env.py`（§1.6）。
  3. **前置修复**：`app/models.py` 46 处 `server_default=func.now()` → `server_default=text("CURRENT_TIMESTAMP")`（§2.4）。
  4. `init_tables()` 改造为「SQLite 沿用 create_all / MySQL 只校验 alembic_version、不 create_all」（§1.3）。
  5. 对 MySQL 执行 autogenerate 生成 baseline（28 表），人工 review 后 `alembic upgrade head`。
- **验收标准**：
  - 全新 MySQL 库 `alembic upgrade head` 后：28 张业务表 + `alembic_version` 全部建立，`SHOW TABLES` 数量 = 29（含版本表）。
  - MySQL 建表 DDL 中**无 `DEFAULT now()`**（全为 `DEFAULT CURRENT_TIMESTAMP`）；`BigIntPK` 列为 `BIGINT ... AUTO_INCREMENT`。
  - `alembic downgrade base` 能清空 28 表（版本表清空/移除），再 `upgrade head` 幂等重建。
  - `init_tables()` 在 `DATABASE_URL=mysql...` 下**不再**调用 create_all；在 `sqlite` 下行为与现状一致（含 env 注入 sqlite 的测试库）。
  - `run_event_worker.py` 与 `app/main.py` 启动不因本改造报错（SQLite dev 冒烟通过）。

---

### T01 会话存档数据层（6 模型 + 迁移 + 权限 + 解密原语 + schema）

- **文件**：`app/models.py`（改：新增 6 模型）、`migrations/versions/<chatarchive>.py`（新，autogenerate）、`app/rbac.py`（改）、`app/crypto_archive.py`（新）、`app/schemas.py`（改）
- **依赖**：T00
- **优先级**：P0
- **要点**：见旧清单 §2.5 / §2.7 / §2.1 / §2.6。**建表方式变更**：6 模型加入后，不再靠 `init_tables()`，而是 `alembic revision --autogenerate -m "chatarchive: 6 tables"` + `alembic upgrade head`。
- **验收标准**：
  - 对 MySQL autogenerate 生成第二个 migration，review 后 `alembic upgrade head`：**34 张业务表 + `alembic_version`**（28 + 6）。
  - 6 表字段/索引/`uk_ca_*`/`idx_ca_*`/comment 与 §2.5 完全一致；无 `DEFAULT now()`。
  - `decrypt_chatdata_item` 用 `verify_chatarchive_decrypt.py` 同款 mock 自测 PASS（沿用原口径）。
  - 三个权限点常量进 `ALL_PERMS`，角色映射正确。

---

### T02 防腐层 + 行级权限构造器 + 崩溃恢复

- **文件**：`wecom_client/msgaudit.py`（新）、`app/data_scope.py`（改）、`app/sync/customer_init.py`（改）
- **依赖**：T01（data_scope 依赖 models；msgaudit 无硬依赖但同批推进）
- **优先级**：P0
- **要点**：见旧清单 §2.2 / §2.8 / §2.11。
- **验收标准**：`apply_chat_archive_scope` 单测覆盖 ALL/SELF/DEPT/SUB + 存档员工交集；`MsgAuditClient` token scope 恒为 `chatarchive`（不复用 contact scope）。

---

### T03 独立拉取引擎 + 定时调度 + 主程序挂载

- **文件**：`app/sync/chatarchive.py`（新）、`app/sync/scheduler.py`（改）、`app/main.py`（改）
- **依赖**：T01 + T02
- **优先级**：P0
- **要点**：见旧清单 §2.3 / §2.9 / §2.10。
- **验收标准**：mock `MsgAuditClient` 跑通「拉取→解密→落库→游标推进→统计聚合→崩溃恢复」，重点验证：页级游标、死信不卡链、多版本私钥选钥、`msgid` 幂等去重；5 分钟 interval 注册成功且 running 去重。

---

### T04 路由层（存档员工 / 配置 / 同步触发 / 会话查看统计）

- **文件**：`app/routers/chatarchive.py`（新）+ 如需补 T03 遗漏字段则回填 `app/schemas.py`
- **依赖**：T01 + T02 + T03
- **优先级**：P1
- **要点**：见旧清单 §2.4。
- **验收标准**：4 组路由权限点/行级注入/脱敏/404 防探测全覆盖；`/messages/{msgid}/reveal` 与 `/media/{sdkfileid}` 留 T3（前端阶段），不阻塞本轮。

---

### 任务依赖图

```mermaid
graph TD
    T00[T00 基础设施<br/>Alembic + MySQL 基线 + server_default 修复]
    T01[T01 会话存档数据层<br/>6模型+迁移+rbac+crypto_archive+schemas]
    T02[T02 防腐层+行级权限+崩溃恢复<br/>msgaudit/data_scope/customer_init]
    T03[T03 同步引擎+调度+挂载<br/>chatarchive.py/scheduler/main]
    T04[T04 路由层<br/>routers/chatarchive.py]
    T00 --> T01
    T01 --> T02
    T01 --> T03
    T02 --> T03
    T03 --> T04
    T02 --> T04
```

---

## 四、风险与待确认

| # | 风险/待确认 | 影响 | 建议 / 结论 |
|---|---|---|---|
| 1 | **create_all 与 Alembic 双轨冲突** | 若两者对同一 MySQL 库跑，schema 与 `alembic_version` 脱节 | 已解决：`init_tables()` 在 MySQL 下**彻底不 create_all**（§1.3）；单轨 |
| 2 | MySQL 连接信息如何提供 | 影响 Alembic 与 app 连接串一致性 | 两者都复用 `app.db._resolve_database_url()`：CI/部署用 `DATABASE_URL` env，生产可 `system_db_config`（重启生效）；Alembic 执行前需 SQLite 元库可读（现状已满足） |
| 3 | 索引命名全局唯一性 | team-lead 前提「MySQL 索引名全局」需纠正 | MySQL 普通索引名**表内唯一**，非全局；无 `ForeignKey` 故无 schema 级撞名；现有 `idx_/uk_` 前缀**保留即可**，6 表用 `uk_ca_/idx_ca_`（§2.7） |
| 4 | `scripts/migrate_sqlite_to_mysql.py` 与 Alembic 并存 | 该脚本用 `create_all` 建目标库并搬数据，与「存量可重建 + Alembic 唯一入口」冲突 | 标注**废弃/停用**；若仍要保留数据搬运能力，需拆成「建库走 Alembic + 纯数据复制走脚本」两步，避免 create_all 绕过版本号 |
| 5 | `_ensure_added_columns` / `_ensure_added_indexes` 在 MySQL 下的去留 | 若在 MySQL 分支继续跑会绕过 Alembic | 已解决：这些函数随 create_all 一起只保留在 SQLite 分支；MySQL 下由 migration 覆盖（那 3 个补列本就已在 models 中，会被 baseline 纳入） |
| 6 | `Text`（64KB）容量上限 | 会话正文 / 规则快照 / raw_body 若超 64KB 会截断报错 | 当前 IM 正文与 JSON 列表均 <64KB，暂不处理；留 P2 评估是否需要 `MEDIUMTEXT`/`LONGTEXT`（尤其 `wecom_chat_archive_msg.content_enc` 与 deadletter.raw_payload） |
| 7 | MySQL 版本与字符集排序规则 | `DATETIME DEFAULT CURRENT_TIMESTAMP`、utf8mb4 依赖 MySQL 5.6.5+（推荐 8.0） | 明确目标 **MySQL 8.0.x**，`charset=utf8mb4`；排序规则建议 `utf8mb4_general_ci` 或 `utf8mb4_0900_ai_ci`，待运维确认 |
| 8 | 大量测试 `Base.metadata.create_all` 直接建库 | 迁 Alembic 是否破坏既有测试 | 不影响：这些测试建的是独立 SQLite 内存/临时库，且 `init_tables` 对 sqlite 保留 create_all；**MySQL QA 隔离库建议改为 `alembic upgrade head` 建库**（顺带验证迁移本身） |
| 9 | baseline autogenerate 依赖一个可用 MySQL 实例 | 生成阶段需要真实 MySQL | 迁移目标本就是 MySQL，环境必备；若暂无可先 `DATABASE_URL` 指向 MySQL 一次性生成 + review 存档，后续升级走已提交的 migration |

---

## 附录 A：迁移 + 启动流程（sequenceDiagram）

```mermaid
sequenceDiagram
    autonumber
    participant OP as 部署/工程师
    participant ALC as Alembic Core
    participant ENV as migrations/env.py
    participant DB as app.db
    participant MYSQL as MySQL

    OP->>ALC: alembic upgrade head
    ALC->>ENV: 运行 env.py（online 模式）
    ENV->>DB: _resolve_database_url()
    DB-->>ENV: (url, source)  # env / system_db_config / sqlite-fallback
    ENV->>ENV: target_metadata = Base.metadata（import app.models 注册 28+6 表）
    ENV->>ALC: set_main_option(sqlalchemy.url, url)
    ALC->>MYSQL: create_engine(url)（同步 pymysql，NullPool）
    ALC->>MYSQL: 读取 alembic_version，应用未执行的 migration
    MYSQL-->>ALC: schema 就绪（baseline→28 表；+chatarchive→34 表）

    Note over OP,MYSQL: 应用启动阶段
    OP->>DB: 启动 uvicorn（app/main.py → init_tables()）
    alt DATABASE_URL 为 sqlite（本地/测试）
        DB->>DB: create_all + _ensure_added_columns + _ensure_added_indexes
    else DATABASE_URL 为 mysql（env/table）
        DB->>MYSQL: 仅校验 alembic_version 存在性（不建表）
        DB-->>DB: 缺失 → WARNING「请先 alembic upgrade head」
    end
```

## 附录 B：Alembic 层结构（classDiagram）

```mermaid
classDiagram
    class app_db {
        +Base metadata
        +engine
        +_resolve_database_url() tuple
        +init_tables() None
        +_verify_alembic_schema() None
    }
    class env_py {
        +target_metadata
        +run_migrations_online() None
        +run_migrations_offline() None
    }
    class alembic_ini {
        +script_location
        +prepend_sys_path
        +sqlalchemy_url(占位)
    }
    class baseline_migration {
        +revision
        +upgrade()
        +downgrade()
    }
    class chatarchive_migration {
        +revision
        +down_revision
        +upgrade()
        +downgrade()
    }
    env_py ..> app_db : 复用 _resolve_database_url + Base.metadata
    alembic_ini ..> env_py : script_location 指向 migrations
    baseline_migration ..> app_db : 依据 Base.metadata autogenerate（28 表）
    chatarchive_migration ..> baseline_migration : down_revision 链（6 表增量）
```

## 附录 C：迁移目录结构

```
wecom-admin/
├── alembic.ini
├── migrations/
│   ├── env.py
│   ├── script.py.mako
│   └── versions/
│       ├── xxxx_baseline_w1_w10_28_tables.py      # T00
│       └── yyyy_chatarchive_6_tables.py           # T01
├── app/
│   ├── models.py      # server_default 修复（T00）+ 6 模型（T01）
│   └── db.py          # init_tables 分流（T00）
└── requirements.txt   # + alembic==1.14.0（T00）
```

## 附录 D：迁移相关共享知识（在旧清单 12 条之上新增）

13. **迁移纪律**：任何表结构增/改/删 = 改 `app/models.py` → `alembic revision --autogenerate`（对 MySQL）→ 人工 review → `alembic upgrade head`；**禁止**在 MySQL 上手改 DDL、**禁止** MySQL 下 `create_all`。
14. **`server_default` 口径**：时间默认值一律 `text("CURRENT_TIMESTAMP")`（模块级 `NOW` 常量）；**禁用 `func.now()` 作 server_default**（MySQL 编译成 `DEFAULT now()` 非法）。`onupdate=func.now()` 可保留（客户端表达式，非 DDL）。
15. **连接串单一来源**：Alembic 与 app 共用 `app.db._resolve_database_url()`，禁止各自解析 env / 各自硬编码。
16. **方言分流**：`init_tables()` 与 `_create_engine_for_url()` 都以 `DATABASE_URL.startswith("sqlite")` 判方言；SQLite 走 create_all，MySQL 走 Alembic。
17. **索引命名**：保留 `uk_/idx_` 表前缀（会话存档 `uk_ca_/idx_ca_`）；MySQL 表内唯一即可，保留前缀是为了可读性 + SQLite dev 兼容。
18. **部署顺序**：先 `alembic upgrade head`，再启动 `app/main.py` 与 `run_event_worker.py`；迁移遗漏只告警不阻断（防御口径，但生产列为强制前置）。
