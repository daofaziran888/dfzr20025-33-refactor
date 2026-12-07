"""开采方案领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

除通用状态动作外，``确认选材`` 类动作会复用资料筛选契约，按原申请矿区
选取匹配的储量台账记录，并把实际使用的储量证据留存到资料工作流。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService


class PlanService(BaseModuleService):
    MODULE = "plan"
    ENTITY = "开采方案"
    OPERATION_TERM = "提交确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["矿区编号", "方案编号", "开采方式", "设计产能", "设计年限", "编制单位", "审核状态"]
    REQUIRED_FIELDS = ["矿区编号", "方案编号", "开采方式"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "提交确认": "待确认",
        "提交开采方案": "已确认",
        "确认选材": "已确认",
        "确认储量材料": "已确认",
        "留存储量证据": "已确认",
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    #: 触发“按筛选契约选材并留存证据”的动作名。
    MATERIAL_CONFIRM_ACTIONS = {"确认选材", "确认储量材料", "留存储量证据"}

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """通用状态流转提交后，再执行选材留证（工作流仓储使用独立事务）。"""
        if action in self.MATERIAL_CONFIRM_ACTIONS:
            entry, message = super().run_action(entry_id, action)
            if entry is not None:
                from app.services.material_case import WorkflowError, material_workflow

                try:
                    result = material_workflow.confirm_plan_materials(entry_id)
                except WorkflowError as exc:
                    return entry, f"{message}；选材留证未完成：{exc.message}"
                if result.get("ok"):
                    return entry, f"{message}；{result['message']}"
                return entry, f"{message}；选材留证失败：{result.get('message')}"
            return entry, message
        return super().run_action(entry_id, action)
