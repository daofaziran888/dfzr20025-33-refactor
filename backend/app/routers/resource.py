"""统一资源接口：查询、导出、登记和动作按模块 key 分派到领域服务。

列表与监管导出的筛选读取统一走 ``app.filters.read_resource_filter``
共用契约；CSV 渲染统一走 ``app.regulatory_csv``。两个入口的既有参数
语义、列表总数与监管文件列定义均保持不变。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse

from app.filters import read_resource_filter
from app.regulatory_csv import regulatory_csv_response
from app.schemas import ActionPayload, ActionResult, EntryPayload, PageResult
from app.services import service_for

router = APIRouter(prefix="/api", tags=["业务资源"])


def require_service(module: str):
    service = service_for(module)
    if service is None:
        raise HTTPException(status_code=404, detail=f"未知业务模块：{module}")
    return service


@router.get("/{module}", response_model=PageResult[dict])
def list_entries(
    module: str,
    request: Request,
    response: Response,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> PageResult[dict]:
    service = require_service(module)
    # 共用读取契约：列表与导出唯一的筛选解析入口。
    selection = read_resource_filter(
        request.query_params,
        service.LIST_FIELDS,
        keyword=keyword,
        status=status,
    )
    items, total = service.list_entries(
        filters=selection.field_filters,
        keyword=selection.keyword,
        status=selection.status,
        page=page,
        size=size,
    )
    # 多实例交替读取时，调用方可凭响应头/响应体核对实际采纳的规则契约。
    for header, value in selection.headers().items():
        response.headers[header] = value
    return PageResult(
        items=items,
        total=total,
        page=page,
        size=size,
        filter_contract=selection.contract_id,
        filter_rule_profile=selection.rule_profile,
        applied_filters=selection.criteria(),
    )


@router.get("/{module}/export")
def export_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> StreamingResponse:
    service = require_service(module)
    # 与列表完全相同的筛选读取契约；导出不分页，一次取全部匹配记录。
    selection = read_resource_filter(
        request.query_params,
        service.LIST_FIELDS,
        keyword=keyword,
        status=status,
    )
    items, matched_total = service.list_entries(
        filters=selection.field_filters,
        keyword=selection.keyword,
        status=selection.status,
        page=1,
        size=None,
    )
    return regulatory_csv_response(
        module,
        service.LIST_FIELDS,
        items,
        selection=selection,
        matched_total=matched_total,
    )


@router.get("/{module}/{entry_id}", response_model=dict)
def get_entry(module: str, entry_id: int) -> dict[str, Any]:
    service = require_service(module)
    entry = service.get_entry(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"{service.ENTITY} {entry_id} 不存在或已归档")
    return entry


@router.post("/{module}", response_model=ActionResult)
def create_entry(module: str, payload: EntryPayload) -> ActionResult:
    service = require_service(module)
    entry, missing = service.create_entry(payload.values)
    if missing:
        return ActionResult(ok=False, message=f"缺少必填字段：{'、'.join(missing)}")
    return ActionResult(ok=True, message=f"{service.ENTITY}已登记", entry=entry)


@router.post("/{module}/{entry_id}/actions", response_model=ActionResult)
def run_action(module: str, entry_id: int, payload: ActionPayload) -> ActionResult:
    service = require_service(module)
    entry, message = service.run_action(entry_id, payload.action.strip())
    return ActionResult(ok=entry is not None, message=message, entry=entry)
