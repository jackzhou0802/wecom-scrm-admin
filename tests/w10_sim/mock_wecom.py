# -*- coding: utf-8 -*-
"""仿真企微内存后端（W10 T5 压测基建，w10_design.md §T5.1）。

内存持有确定性生成的 600 成员白名单 + 60 万跟进关系（45 万独立客户，
30% 口径跨成员共享），以 HTTP 服务形态模拟企微 API 子集：

- GET  /cgi-bin/gettoken                                     （TokenStore 真实链路）
- GET  /cgi-bin/externalcontact/get_follow_user_list         （初始化引擎 ①）
- POST /cgi-bin/externalcontact/batch/get_by_user            （初始化引擎 ③，cursor 分页 ≤100/页）
- GET  /cgi-bin/externalcontact/list                         （增量引擎，cursor 分页 ≤100/页）
- GET  /cgi-bin/externalcontact/get                          （单查，压测链路完整性备用）

管理面（/_sim/*，压测 harness 专用，不属于企微协议）：
- GET  /_sim/summary        数据规模摘要（成员/关系/独立客户/确定性摘要 SHA1）
- GET  /_sim/stats          按端点调用计数（对账 batch 调用数 ≈ 6000+）
- POST /_sim/stats/reset    计数清零
- POST /_sim/inject         故障注入 {"endpoint_substring": "...", "times": N}（后续 N 次
                             匹配请求返回 errcode=81013，验证引擎重试/豁免）
- GET  /_sim/injections     查看剩余注入；POST /_sim/injections/clear 清空
- POST /_sim/latency        响应延迟模拟 {"ms": N}（默认 0，频控由客户端 RateLimiter 真实承担）
- POST /_sim/delta/add-pairs 小变更轮注入 {"count": N}：生成新客户并挂到轮转成员（delta 压测）

运行：python tests/w10_sim/mock_wecom.py --port 18901 --members 600 --per-member 1000
数据生成见 seed.py（确定性算术，同参数同数据，可重放对账）。
"""
import argparse
import hashlib
import threading
import time
from collections import Counter
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from seed import SimSpec, build_sim_data

# 企微协议分页上限（externalcontact.py 同口径）
BATCH_PAGE_LIMIT = 100
LIST_PAGE_LIMIT = 100

app = FastAPI(title="w10-sim-wecom", docs_url=None, redoc_url=None)

# ---------------------------------------------------------------------------
# 内存态（build_sim_data 生成；_state 锁保护注入/计数等可变域）
# ---------------------------------------------------------------------------
_state_lock = threading.Lock()
_state: Dict[str, Any] = {
    "spec": None,
    "relations": None,      # {uid: sorted list[euid]}
    "customers": None,      # {euid: {"name","unionid","type","gender"}}
    "extra_pairs": [],      # /_sim/delta/add-pairs 注入的追加对 [(uid, euid)]
    "endpoint_calls": Counter(),
    "injections": [],       # [{"endpoint_substring": str, "times": int}]
    "latency_ms": 0,
}


def init_state(spec: SimSpec) -> None:
    """装配仿真数据（bench/测试入口调用）。"""
    relations, customers = build_sim_data(spec)
    with _state_lock:
        _state["spec"] = spec
        _state["relations"] = relations
        _state["customers"] = customers


def _sim_error() -> Dict[str, Any]:
    return {"errcode": 81013, "errmsg": "sim injected failure (81013)"}


def _check_injection(request: Request) -> Optional[JSONResponse]:
    """故障注入检查：路径匹配且剩余次数 > 0 → 返回错误响应并扣减。"""
    with _state_lock:
        for inj in _state["injections"]:
            sub = inj["endpoint_substring"]
            if sub in request.url.path and inj["times"] > 0:
                inj["times"] -= 1
                return JSONResponse(_sim_error())
    return None


def _count(path: str) -> None:
    with _state_lock:
        _state["endpoint_calls"][path] += 1


def _maybe_delay() -> None:
    ms = _state.get("latency_ms") or 0
    if ms > 0:
        time.sleep(ms / 1000.0)


# ---------------------------------------------------------------------------
# 企微协议端点
# ---------------------------------------------------------------------------
@app.get("/cgi-bin/gettoken")
async def gettoken(corpid: str = "", corpsecret: str = "") -> Dict[str, Any]:
    _count("gettoken")
    blocked = _check_injection_path("/cgi-bin/gettoken")
    if blocked:
        return blocked
    _maybe_delay()
    # mock 不校验 corpid/secret 内容（防泄漏口径：请求参数不落日志）
    return {"errcode": 0, "errmsg": "ok", "access_token": "sim_access_token_0001", "expires_in": 7200}


def _check_injection_path(path: str) -> Optional[JSONResponse]:
    with _state_lock:
        for inj in _state["injections"]:
            if inj["endpoint_substring"] in path and inj["times"] > 0:
                inj["times"] -= 1
                return JSONResponse(_sim_error())
    return None


@app.get("/cgi-bin/externalcontact/get_follow_user_list")
async def follow_user_list() -> Dict[str, Any]:
    _count("get_follow_user_list")
    blocked = _check_injection_path("get_follow_user_list")
    if blocked:
        return blocked
    _maybe_delay()
    relations = _state["relations"]
    return {"errcode": 0, "follow_user": [{"userid": uid} for uid in sorted(relations)]}


@lru_cache(maxsize=8)
def _expand_batch_stream(members: Tuple[str, ...]) -> Tuple[Tuple[str, str], ...]:
    """batch/get_by_user 请求 → 有序 (uid, euid) 流（按成员序 + 关系字典序）。

    分页请求每次重新展开 10 万级列表开销大（页数 × shard 规模），按请求成员
    元组缓存展开结果（LRU 8 项覆盖初始化 6 个分片的分页窗口）。
    追加对（/_sim/delta/add-pairs）并入流（delta 引擎拉新对详情的必经路径）。
    """
    relations = _state["relations"]
    extra = _state["extra_pairs"]
    stream: List[Tuple[str, str]] = []
    for uid in members:
        base = list(relations.get(uid, ()))
        base.extend(euid for u, euid in extra if u == uid)
        for euid in sorted(set(base)):
            stream.append((uid, euid))
    return tuple(stream)


@app.post("/cgi-bin/externalcontact/batch/get_by_user")
async def batch_get_by_user(request: Request) -> Dict[str, Any]:
    _count("batch_get_by_user")
    blocked = _check_injection_path("batch/get_by_user")
    if blocked:
        return blocked
    _maybe_delay()
    body = await request.json()
    members = tuple(str(m) for m in body.get("userid_list") or [])
    if not members or len(members) > 100:
        return JSONResponse({"errcode": 40005, "errmsg": "invalid userid_list"})
    offset = int(body.get("cursor") or 0)
    stream = _expand_batch_stream(members)
    page = stream[offset:offset + BATCH_PAGE_LIMIT]
    customers = _state["customers"]
    entries = []
    for uid, euid in page:
        cu = customers[euid]
        entries.append({
            "external_contact": {
                "external_userid": euid,
                "name": cu["name"],
                "type": cu["type"],
                "gender": cu["gender"],
                "unionid": cu["unionid"],
            },
            "follow_info": {
                "userid": uid,
                "createtime": cu["createtime"],
                "add_way": 1,
                "state": "sim_channel",
                "remark": f"sim-{euid}",
            },
        })
    next_cursor = str(offset + BATCH_PAGE_LIMIT) if offset + BATCH_PAGE_LIMIT < len(stream) else ""
    return {"errcode": 0, "external_contact_list": entries, "next_cursor": next_cursor}


@lru_cache(maxsize=1024)
def _member_uid_list(uid: str) -> Tuple[str, ...]:
    """单成员客户列表（externalcontact/list 分页流；增量追加对即时并入）。"""
    relations = _state["relations"]
    extra = _state["extra_pairs"]
    base = list(relations.get(uid, ()))
    for u, euid in extra:
        if u == uid:
            base.append(euid)
    return tuple(sorted(set(base)))


@app.get("/cgi-bin/externalcontact/list")
async def contact_list(userid: str, cursor: str = "") -> Dict[str, Any]:
    _count("externalcontact_list")
    blocked = _check_injection_path("externalcontact/list")
    if blocked:
        return blocked
    _maybe_delay()
    offset = int(cursor or 0)
    euids = _member_uid_list(userid)
    page = euids[offset:offset + LIST_PAGE_LIMIT]
    next_cursor = str(offset + LIST_PAGE_LIMIT) if offset + LIST_PAGE_LIMIT < len(euids) else ""
    return {"errcode": 0, "external_userid": page, "next_cursor": next_cursor}


@app.get("/cgi-bin/externalcontact/get")
async def contact_get(external_userid: str) -> Dict[str, Any]:
    _count("externalcontact_get")
    blocked = _check_injection_path("externalcontact/get")
    if blocked:
        return blocked
    _maybe_delay()
    cu = _state["customers"].get(external_userid)
    if cu is None:
        return JSONResponse({"errcode": 84061, "errmsg": "external_contact not found"})
    return {
        "errcode": 0,
        "external_contact": {
            "external_userid": external_userid,
            "name": cu["name"], "type": cu["type"], "gender": cu["gender"],
            "unionid": cu["unionid"],
        },
        "follow_user": [{"userid": cu["owner"], "remark": f"sim-{external_userid}"}],
    }


# ---------------------------------------------------------------------------
# 管理面（/_sim/*）
# ---------------------------------------------------------------------------
class InjectBody(BaseModel):
    endpoint_substring: str
    times: int = 1


class LatencyBody(BaseModel):
    ms: int = 0


class AddPairsBody(BaseModel):
    count: int = 1000


@app.get("/_sim/summary")
async def sim_summary() -> Dict[str, Any]:
    relations = _state["relations"]
    customers = _state["customers"]
    extra = _state["extra_pairs"]
    pair_total = sum(len(v) for v in relations.values()) + len(extra)
    return {
        "spec": {"members": len(relations), "per_member": _state["spec"].per_member
                 if _state["spec"] else None},
        "pair_total": pair_total,
        "customer_total": len(customers) + len({e for _, e in extra}),
        "extra_pairs": len(extra),
    }


@app.get("/_sim/stats")
async def sim_stats() -> Dict[str, Any]:
    with _state_lock:
        return {"endpoint_calls": dict(_state["endpoint_calls"])}


@app.post("/_sim/stats/reset")
async def sim_stats_reset() -> Dict[str, Any]:
    with _state_lock:
        _state["endpoint_calls"].clear()
    return {"errcode": 0}


@app.post("/_sim/inject")
async def sim_inject(body: InjectBody) -> Dict[str, Any]:
    with _state_lock:
        _state["injections"].append({"endpoint_substring": body.endpoint_substring,
                                     "times": body.times})
    return {"errcode": 0}


@app.get("/_sim/injections")
async def sim_injections() -> Dict[str, Any]:
    with _state_lock:
        return {"injections": [dict(x) for x in _state["injections"]]}


@app.post("/_sim/injections/clear")
async def sim_injections_clear() -> Dict[str, Any]:
    with _state_lock:
        _state["injections"].clear()
    return {"errcode": 0}


@app.post("/_sim/latency")
async def sim_latency(body: LatencyBody) -> Dict[str, Any]:
    with _state_lock:
        _state["latency_ms"] = max(0, int(body.ms))
    return {"errcode": 0, "latency_ms": _state["latency_ms"]}


@app.post("/_sim/delta/add-pairs")
async def sim_add_pairs(body: AddPairsBody) -> Dict[str, Any]:
    """小变更轮：生成 count 个新客户挂到轮转成员（确定性前缀 ext9*）。"""
    relations = _state["relations"]
    members = sorted(relations)
    added: List[Tuple[str, str]] = []
    with _state_lock:
        offset = len(_state["extra_pairs"])
        for k in range(int(body.count)):
            euid = f"ext9{offset + k:07d}"
            uid = members[(offset + k) % len(members)]
            cu = _state["customers"].setdefault(
                euid, {"name": f"增量客户{offset + k}", "unionid": f"union_sim_{offset + k}",
                       "type": 2, "gender": 1, "createtime": 1730000000 + offset + k,
                       "owner": uid})
            cu["owner"] = uid
            _state["extra_pairs"].append((uid, euid))
            added.append((uid, euid))
    # 追加对并入缓存（增量拉取可见性：单成员列表流 + 批量详情流都要清）
    _member_uid_list.cache_clear()
    _expand_batch_stream.cache_clear()
    return {"errcode": 0, "added": len(added),
            "digest": hashlib.sha1(str(added).encode()).hexdigest()[:16]}


@app.get("/healthz")
async def healthz() -> Dict[str, str]:
    return {"status": "ok"}


def main() -> None:
    parser = argparse.ArgumentParser(description="W10 仿真企微内存后端")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18901)
    parser.add_argument("--members", type=int, default=600)
    parser.add_argument("--per-member", type=int, default=1000)
    args = parser.parse_args()
    init_state(SimSpec(members=args.members, per_member=args.per_member))
    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
