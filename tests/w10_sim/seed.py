# -*- coding: utf-8 -*-
"""压测数据 seed（W10 T5，确定性可重放）。

规模口径（w10_design.md §T5.1 / 派单口径）：
- 600 成员 × ~1000 客户 = 60 万跟进关系，45 万独立客户（30% 口径跨成员共享）
- 确定性算术生成（无随机源），同参数同数据：摘要 SHA1 打印供双库对账
- dry-run 缩放：--scale 0.1 → 60 成员 × 1000 = 6 万对 / 4.5 万独立客户

分配算法（均衡 + 无冲突）：
- owner 关系：i ∈ [0, unique_customers) → owner = members[i % members]，
  每成员独占 unique/members 条；
- 共享关系：j ∈ [0, share_pairs) → 客户 ext{j} 挂第二成员 members[(j*17+5) % members]，
  17 与 members 互质且 5 mod members ≠ 0 → 第二成员永不与 owner 重合（j*17+5 ≡ j
  无整数解），数学上无冲突；每成员共享条数均匀（±1）。

用途边界：
- 数据只存在于 mock 企微内存中，落库一律走引擎共享层（加密/盲索引/软删口径不旁路）
- 压测库准备（prepare_bench_db）仅建表 + 写接入配置行（contact_secret 走
  EnvelopeCipher 真加密，服务端构建 client 需可解密）；绝不指向 scrm/scrm_qa
"""
import hashlib
import json
from dataclasses import dataclass
from typing import Any, Dict, List, Tuple


@dataclass(frozen=True)
class SimSpec:
    """仿真规模参数（全参确定性）。"""
    members: int = 600          # 跟进成员数
    per_member: int = 1000      # 每成员关系目标数（独占 + 共享 ≈ per_member）
    prefix: str = "ext"         # 客户 external_userid 前缀

    @property
    def unique_customers(self) -> int:
        """独立客户数：总对数 × 75% 向下取整到成员整除边界（60 万 → 45 万）。

        owner 关系每成员均分（余数并入共享池），独立客户数 = owner 对数。
        """
        total_pairs = self.members * self.per_member
        owner = (total_pairs * 3 // 4) - ((total_pairs * 3 // 4) % self.members)
        return owner


def build_sim_data(spec: SimSpec) -> Tuple[Dict[str, List[str]], Dict[str, Dict[str, Any]]]:
    """确定性生成 (relations, customers)。

    relations: {uid: sorted list[euid]}——owner 关系 + 第二成员共享关系
    customers: {euid: 详情 dict}（unionid 明文仅存在于 mock 内存；
               落库由 upsert_contact_details 真加密 + 盲索引，不落明文）
    """
    members: List[str] = [f"uid{i:04d}" for i in range(spec.members)]
    total_pairs = spec.members * spec.per_member
    # owner 关系 = 75% 总对数，向下取整到成员整除边界（每成员独占条数严格均分）
    owner_pairs = (total_pairs * 3 // 4) - ((total_pairs * 3 // 4) % spec.members)
    share_pairs = total_pairs - owner_pairs     # 共享对（30% 口径：15/60 ≈ 25% 实占比）

    # 独立客户 = owner_pairs 条（每条独占关系对应一个新客户）
    relations: Dict[str, List[str]] = {uid: [] for uid in members}
    customers: Dict[str, Dict[str, Any]] = {}
    for i in range(owner_pairs):
        euid = f"{spec.prefix}{i:07d}"
        uid = members[i % spec.members]
        relations[uid].append(euid)
        customers[euid] = {
            "name": f"仿真客户{i}",
            "unionid": f"union_sim_{i}",
            "type": 2,
            "gender": 1 + (i % 2),
            "createtime": 1700000000 + i // 1000,  # 秒级时间戳确定性递增
            "owner": uid,
        }
    # 共享对：客户 ext{j} 增加第二成员（(j*17+5)%members 与 owner j%members 永不重合）
    for j in range(share_pairs):
        euid = f"{spec.prefix}{j:07d}"
        uid2 = members[(j * 17 + 5) % spec.members]
        if euid not in customers:  # share_pairs > owner_pairs 防御（正常参数不会）
            customers[euid] = {
                "name": f"仿真客户{j}", "unionid": f"union_sim_{j}",
                "type": 2, "gender": 1, "createtime": 1700000000 + j // 1000,
                "owner": members[j % spec.members],
            }
            relations[customers[euid]["owner"]].append(euid)
        relations[uid2].append(euid)

    for uid in relations:
        relations[uid] = sorted(relations[uid])
    return relations, customers


def sim_digest(spec: SimSpec) -> str:
    """确定性摘要（对账：同参数两次生成 SHA1 一致 → 可重放）。"""
    relations, customers = build_sim_data(spec)
    payload = {
        "members": sorted(relations.keys()),
        "pairs": sum(len(v) for v in relations.values()),
        "customers": len(customers),
        "first_pairs": {k: relations[k][:3] for k in sorted(relations)[:3]},
    }
    return hashlib.sha1(json.dumps(payload, sort_keys=True,
                                   ensure_ascii=False).encode()).hexdigest()


# ---------------------------------------------------------------------------
# 压测库准备（独立 bench 库，绝不指向 scrm/scrm_qa）
# ---------------------------------------------------------------------------
DEFAULT_BENCH_SQLITE = "sqlite:///data/w10_bench.db"
DEFAULT_BENCH_MYSQL = "mysql+pymysql://scrm_app:Scrm2026!App@127.0.0.1:3306/scrm_bench?charset=utf8mb4"


def prepare_bench_db(db_url: str, kek: str, reset: bool = True) -> str:
    """建表 + 写接入配置行（contact_secret 真加密）。返回最终 db_url。

    reset=True（init/all 模式）：drop_all 重建空库；
    reset=False（delta/query 复测模式）：保留已灌数据（create_all 幂等）。
    MySQL 且库不存在 → 自动 CREATE DATABASE（仅 scrm_bench；生产库保护：
    明确拒绝 URL 指向 scrm / scrm_qa）。
    """
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker

    from app.crypto import EnvelopeCipher
    from app.db import Base
    import app.models  # noqa: F401

    # 生产库保护：压测库禁止指向业务/测试库
    low = db_url.lower()
    for banned in ("/scrm?", "/scrm_qa?", "/scrm/", "/scrm_qa/"):
        if banned in low:
            raise SystemExit(f"压测库禁止指向受保护库：{banned.strip('/?')}（{db_url}）")

    engine_url = db_url
    if db_url.startswith("mysql"):
        # 先不选库连接检测库存在：scrm_app 仅 db 级权限（无全局 CREATE），
        # 库存在 → 跳过建库；不存在 → 尝试 CREATE（失败给出人工建库指引）
        base_url = db_url.split("?")[0].rsplit("/", 1)[0]
        db_name = db_url.split("?")[0].rsplit("/", 1)[1]
        exists = False
        try:
            boot = create_engine(base_url, future=True)
            with boot.connect() as conn:
                row = conn.execute(text("SHOW DATABASES LIKE :n"), {"n": db_name}).scalar()
                exists = row is not None
                if not exists:
                    conn.execute(text(
                        f"CREATE DATABASE `{db_name}` "
                        "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"))
            boot.dispose()
        except Exception as exc:  # noqa: BLE001
            if not exists:
                raise SystemExit(
                    f"压测库 {db_name} 不存在且自动建库失败（scrm_app 无全局 CREATE 权限属预期）"
                    f"——请手动建库后重跑：CREATE DATABASE {db_name} DEFAULT CHARACTER SET "
                    f"utf8mb4 COLLATE utf8mb4_unicode_ci；原始错误：{type(exc).__name__}: {exc}"
                ) from exc

    engine = create_engine(engine_url, future=True, pool_pre_ping=True)
    if reset:
        Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)

    cipher = EnvelopeCipher()
    secret_enc = cipher.encrypt("sim_contact_secret_for_bench")
    with sessionmaker(bind=engine, future=True)() as db:
        from sqlalchemy import select

        from app.models import WeComAccessConfig

        existing = db.execute(select(WeComAccessConfig).where(
            WeComAccessConfig.config_name == "w10_bench")).scalar_one_or_none()
        if existing is None:  # no-reset 复测：配置行已存在则跳过
            db.add(WeComAccessConfig(
                config_name="w10_bench", corp_id="sim_bench_corp",
                contact_secret_enc=json.dumps(secret_enc) if isinstance(secret_enc, (list, dict)) else secret_enc,
                status=1, remark="W10 T5 压测专用配置",
            ))
        db.commit()
    engine.dispose()
    return engine_url


def db_counts(db_url: str) -> Dict[str, int]:
    """行数对账：customer / follow(status=1) / follow(全部) / member。"""
    from sqlalchemy import create_engine, func, select

    from app.models import WeComCustomer, WeComCustomerFollow, WeComMember

    engine = create_engine(db_url, future=True)
    with engine.connect() as conn:
        n_customer = conn.execute(select(func.count()).select_from(WeComCustomer)).scalar()
        n_follow_all = conn.execute(select(func.count()).select_from(WeComCustomerFollow)).scalar()
        n_follow_active = conn.execute(
            select(func.count()).select_from(WeComCustomerFollow)
            .where(WeComCustomerFollow.status == 1)
        ).scalar()
        n_member = conn.execute(select(func.count()).select_from(WeComMember)).scalar()
    engine.dispose()
    return {"customer": int(n_customer), "follow_all": int(n_follow_all),
            "follow_active": int(n_follow_active), "member": int(n_member)}


def shard_stats(db_url: str, init_task_id: int) -> Dict[str, Any]:
    """分片耗时分布（直连库读 shard 行；秒）。"""
    from sqlalchemy import create_engine, select

    from app.models import WeComCustomerInitShard

    engine = create_engine(db_url, future=True)
    with engine.connect() as conn:
        rows = conn.execute(
            select(WeComCustomerInitShard.status, WeComCustomerInitShard.attempt,
                   WeComCustomerInitShard.started_time, WeComCustomerInitShard.finished_time)
            .where(WeComCustomerInitShard.init_task_id == init_task_id)
            .order_by(WeComCustomerInitShard.shard_index)
        ).all()
    engine.dispose()
    durations = sorted(
        (f.finished_time - f.started_time).total_seconds()
        for f in rows if f.started_time and f.finished_time and f.status == "done"
    )
    if not durations:
        return {"shards": len(rows), "done": 0}
    return {
        "shards": len(rows),
        "done": len(durations),
        "p50": durations[len(durations) // 2],
        "p95": durations[int(len(durations) * 0.95)],
        "max": durations[-1],
        "attempts": [f.attempt for f in rows],
    }


if __name__ == "__main__":
    # 自检：确定性 + 规模口径打印
    full = SimSpec(members=600, per_member=1000)
    dry = SimSpec(members=60, per_member=1000)
    print(f"full  spec: members=600 per=1000 pairs={600 * 1000} "
          f"unique≈{600 * 1000 * 3 // 4} digest={sim_digest(full)}")
    print(f"dry   spec: members=60  per=1000 pairs={60 * 1000} "
          f"unique≈{60 * 1000 * 3 // 4} digest={sim_digest(dry)}")
    d1, d2 = sim_digest(full), sim_digest(full)
    print(f"deterministic: {'PASS' if d1 == d2 else 'FAIL'}")
