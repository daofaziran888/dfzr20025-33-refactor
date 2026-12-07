"""业务路由汇总：共用筛选资源路由、资料工作流路由与仪表盘路由。

注册顺序很重要：``material`` 中的字面量路径（如 ``/api/filter-contract``、
``/api/reserve/mineral-stats``）必须先于 ``resource`` 的动态路径
``/api/{module}`` 与 ``/api/{module}/{entry_id}`` 注册，否则会被动态路由
抢先匹配。
"""
from __future__ import annotations

from app.routers import material, resource, dashboard

ROUTERS = [dashboard, material, resource]

# Export resource router for backward compatibility
router = resource.router
