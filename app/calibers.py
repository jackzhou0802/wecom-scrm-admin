# -*- coding: utf-8 -*-
"""全站客户口径常量收口（2026-12-04）。

背景：企微 92132 的 new_contact_cnt 会把在职/离职继承、管理员分配
（add_way=201 内部共享 / 202 分配）计入「新增客户」，且官方接口无法剔除
（add_way=202 时 createtime 被重置为交接日，官方技术支持已确认）。
本地 wecom_customer_follow.add_way 才是可靠依据，因此全站「新增客户」统一
走本地口径，常量收口在此，避免 stats / alerts 各写一份产生漂移。

「流失」不受影响，仍走官方 negative_feedback_cnt（客户删除/拉黑，官方口径
本就不含交接）。
"""
from typing import FrozenSet

# 「真实新增」白名单：只认主动添加来源（1~16：扫描/搜索/名片/群聊/通讯录/
# 微信好友/视频号/会议/客服等），排除 0 未知 / 201 共享 / 202 分配 / 22 / 24
# 等一切流转、被动来源。
ADD_WAY_ACTIVE: FrozenSet[int] = frozenset(range(1, 17))

# 交接来源（离职继承/管理员分配路径）：客户仍被其他成员以此类 add_way 有效持有，
# 则本成员的解除实为内部交接而非客户删除/拉黑（仅影响流失明细 loss_type 标注，
# 流失统计数字不受影响）。
ADD_WAY_TRANSFER: FrozenSet[int] = frozenset((201, 202))
