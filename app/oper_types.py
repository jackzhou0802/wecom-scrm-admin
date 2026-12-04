# -*- coding: utf-8 -*-
"""企微 100178 成员操作日志 · 操作类型码中文名映射（ALERT_BOARD_CONTRACT.md 第一节）。

背景：操作类型枚举此前一直以「类型 N」裸码展示（2026-12-03 发布说明已记为待校准
遗留项）。2026-12-04 契约把 13 种官方枚举钉死为唯一权威表，本模块是该表的**唯一
后端出口**，前端/接口一律从这里取中文名，**不得**再出现「类型 N」字样。

- `OPER_TYPE_NAMES`：code → 中文名（13 种全量，供 /alert-board/oper-types 端点直接返回）
- `ALERTED_OPER_TYPES`：需要预警的类型（规则 1/2=2、规则 4=4、规则 5=21）；
  评估引擎**只允许**对集合内的类型建 items / 判定，其余类型（含 type=1 添加客户）
  一律跳过
- `oper_type_name(code)`：兜底映射，未知 code 返回 f"类型 {code}"，**不抛异常**
  （历史数据可能含官方未收录码，降级展示优于中断评估/接口）
"""
from typing import Dict, FrozenSet

# code → 中文名（企微 100178 官方枚举，契约第一节表格，13 种）
OPER_TYPE_NAMES: Dict[int, str] = {
    1: "添加客户",
    2: "删除客户",
    3: "发起外部群聊",
    4: "新设备登录",
    5: "封禁登录",
    6: "换手机号",
    7: "换绑微信号",
    8: "邀请成员",
    9: "修改昵称",
    10: "修改企业名",
    11: "应用变更",
    21: "锁定设备",
    22: "解锁设备",
}

# 需要预警的操作类型（契约第一节「是否预警」列）
# 2 → 规则 1（单员工）/ 规则 2（全司）；4 → 规则 4；21 → 规则 5
ALERTED_OPER_TYPES: FrozenSet[int] = frozenset((2, 4, 21))

# 语义别名（评估引擎可读性用，值与上表一致）
OPER_TYPE_DEL_CUSTOMER = 2
OPER_TYPE_NEW_DEVICE = 4
OPER_TYPE_DEVICE_LOCK = 21


def oper_type_name(code) -> str:
    """操作类型码 → 中文名。未知/非法 code 兜底返回 f"类型 {code}"，绝不抛异常。"""
    try:
        key = int(code)
    except (TypeError, ValueError):
        return f"类型 {code}"
    return OPER_TYPE_NAMES.get(key, f"类型 {key}")
