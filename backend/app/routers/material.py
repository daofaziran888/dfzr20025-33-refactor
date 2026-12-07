"""资料筛选契约核对、资料收件工作流与监管回查 HTTP 入口。

路由在 ``app.routers`` 中先于通用 ``/api/{module}`` 资源路由注册，
避免字面量路径被动态模块路由抢先匹配。所有工作流逻辑都在
``app.services.material_case.MaterialWorkflow``，这里只做参数读取、
异常映射与响应包装。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from app.filters import (
    contract_descriptor,
    count_by_field,
    read_resource_filter,
)
from app.regulatory_csv import regulatory_csv_response
from app.services import service_for
from app.services.material_case import WorkflowError, material_workflow

router = APIRouter(prefix="/api", tags=["资料筛选与收件监管"])


def _error(exc: WorkflowError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"ok": False, "code": exc.code, "message": exc.message, **exc.extra},
    )


# ------------------------------------------------------- 筛选契约核对
@router.get("/filter-contract")
def get_filter_contract() -> dict[str, Any]:
    """核对当前实例实际采纳的筛选读取契约与旧规则画像。"""
    return {"ok": True, **contract_descriptor()}


@router.get("/filters/contract")
def get_filter_contract_alias() -> dict[str, Any]:
    return get_filter_contract()


@router.get("/statistics/mineral-counts")
def mineral_counts(
    request: Request,
    module: str = Query(default="reserve"),
) -> dict[str, Any]:
    """按矿种单个普通字段统计台账；区域编码/权限/英文 status 不参与分组。"""
    service = service_for(module)
    if service is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail=f"未知业务模块：{module}")
    selection = read_resource_filter(
        request.query_params,
        service.LIST_FIELDS,
        keyword=request.query_params.get("keyword"),
        status=request.query_params.get("status"),
    )
    rows, total = service.list_entries(
        filters=selection.field_filters,
        keyword=selection.keyword,
        status=selection.status,
        page=1,
        size=None,
    )
    counts = count_by_field(rows, "矿种") if "矿种" in service.LIST_FIELDS else {}
    return {
        "ok": True,
        "module": module,
        "group_field": "矿种",
        "total": total,
        "counts": counts,
        "ignored_fields": ["区域编码", "权限", "role", "status(英文键，仅用于审批状态精确匹配)"],
        **selection.meta(),
    }


@router.get("/reserve/mineral-stats")
def reserve_mineral_stats(request: Request) -> dict[str, Any]:
    return mineral_counts(module="reserve", request=request)


@router.get("/reserve/mineral-counts")
def reserve_mineral_counts(request: Request) -> dict[str, Any]:
    return reserve_mineral_stats(request)


# ------------------------------------------------------- 监管取件（全量）
@router.get("/regulatory/records/{module}")
@router.get("/regulator/records/{module}")
def regulatory_records(module: str, request: Request) -> dict[str, Any]:
    """一次监管取件：用共用契约筛选并返回全部符合条件记录（不受 20 上限影响）。"""
    service = service_for(module)
    if service is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail=f"未知业务模块：{module}")
    selection = read_resource_filter(
        request.query_params,
        service.LIST_FIELDS,
        keyword=request.query_params.get("keyword"),
        status=request.query_params.get("status"),
    )
    items, total = service.list_entries(
        filters=selection.field_filters,
        keyword=selection.keyword,
        status=selection.status,
        page=1,
        size=None,
    )
    return {
        "ok": True,
        "module": module,
        "total": total,
        "items": items,
        **selection.meta(),
    }


@router.get("/regulatory/export/{module}")
@router.get("/regulator/export/{module}")
def regulatory_export(module: str, request: Request):
    """监管 CSV 取件别名入口：列顺序与防公式处理同 ``/api/{module}/export``。"""
    service = service_for(module)
    if service is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail=f"未知业务模块：{module}")
    selection = read_resource_filter(
        request.query_params,
        service.LIST_FIELDS,
        keyword=request.query_params.get("keyword"),
        status=request.query_params.get("status"),
    )
    items, total = service.list_entries(
        filters=selection.field_filters,
        keyword=selection.keyword,
        status=selection.status,
        page=1,
        size=None,
    )
    return regulatory_csv_response(module, service.LIST_FIELDS, items,
                                   selection=selection, matched_total=total)


# ------------------------------------------------------- 资料收件案件
@router.post("/material/receipts")
def create_receipt(payload: dict[str, Any]) -> dict[str, Any]:
    try:
        return material_workflow.receive_receipt(payload or {})
    except WorkflowError as exc:
        return _error(exc)  # type: ignore[return-value]


@router.get("/material/receipts")
def list_receipts() -> dict[str, Any]:
    return {"ok": True, "receipts": material_workflow.list_receipts()}


@router.get("/material/receipts/{receipt_no}")
def get_receipt(receipt_no: str) -> dict[str, Any]:
    try:
        case = material_workflow.require_receipt(receipt_no)
    except WorkflowError as exc:
        return _error(exc)  # type: ignore[return-value]
    return {"ok": True, "receipt": case}


@router.post("/material/receipts/{receipt_no}/sign")
def sign_receipt(receipt_no: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    body = payload or {}
    try:
        return material_workflow.sign_receipt(
            receipt_no,
            signed_by=str(body.get("signed_by") or body.get("signer") or body.get("备案员") or "备案员"),
            purpose=body.get("purpose") or body.get("用途"),
            plan_id=body.get("plan_id") or body.get("方案id"),
            approver=body.get("approver") or body.get("审批员"),
            follower=body.get("follower") or body.get("跟进人"),
            remark=body.get("remark") or body.get("备注"),
        )
    except WorkflowError as exc:
        return _error(exc)  # type: ignore[return-value]


@router.post("/material/receipts/{receipt_no}/revoke")
def revoke_receipt(receipt_no: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    body = payload or {}
    try:
        return material_workflow.revoke_receipt(
            receipt_no,
            operator=str(body.get("operator") or body.get("经办") or body.get("经办人") or "另一经办"),
            reason=str(body.get("reason") or body.get("撤发原因") or "资料更正并撤发"),
            correction=body.get("correction") or body.get("更正"),
            issued_by=str(body.get("issued_by") or body.get("issued_by_name") or body.get("监管端") or "监管端"),
            revoke_no=body.get("revoke_no") or body.get("撤发编号"),
            scope=body.get("scope") or body.get("范围"),
            scope_filters=body.get("scope_filters") or body.get("scope_query") or body.get("筛选"),
            follower=body.get("follower") or body.get("跟进人"),
            approver=body.get("approver") or body.get("审批员"),
        )
    except WorkflowError as exc:
        return _error(exc)  # type: ignore[return-value]


@router.post("/material/receipts/{receipt_no}/reintake")
def reintake_receipt(receipt_no: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    body = payload or {}
    try:
        return material_workflow.reintake(
            receipt_no,
            new_receipt_no=body.get("new_receipt_no") or body.get("新收件号"),
            entry_id=body.get("entry_id") or body.get("台账id"),
            operator=body.get("operator") or body.get("经办人"),
            follower=body.get("follower") or body.get("跟进人"),
            reason=body.get("reason") or body.get("原因"),
        )
    except WorkflowError as exc:
        return _error(exc)  # type: ignore[return-value]


@router.post("/material/receipts/{receipt_no}/verify")
@router.get("/material/receipts/{receipt_no}/verify")
def verify_receipt(receipt_no: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    body = payload if isinstance(payload, dict) else {}
    try:
        return material_workflow.verify_receipt(
            receipt_no,
            approver=body.get("approver") or body.get("审批员"),
        )
    except WorkflowError as exc:
        return _error(exc)  # type: ignore[return-value]


@router.post("/material/receipts/{receipt_no}/retry")
def retry_receipt(receipt_no: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    body = payload or {}
    try:
        return material_workflow.retry_receipt(
            receipt_no,
            follower=body.get("follower") or body.get("跟进人"),
            kind=body.get("kind") or body.get("待办类型"),
        )
    except WorkflowError as exc:
        return _error(exc)  # type: ignore[return-value]


@router.post("/material/receipts/{receipt_no}/use")
def use_receipt(receipt_no: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    body = payload or {}
    try:
        return material_workflow.require_usable_material(
            receipt_no, purpose=body.get("purpose") or body.get("用途")
        )
    except WorkflowError as exc:
        return _error(exc)  # type: ignore[return-value]


@router.get("/material/receipts/{receipt_no}/revocation")
def receipt_revocation(receipt_no: str) -> dict[str, Any]:
    try:
        return material_workflow.trace_revocation(receipt_no=receipt_no)
    except WorkflowError as exc:
        return _error(exc)  # type: ignore[return-value]


# ------------------------------------------------------- 监管回查
@router.get("/regulatory/revocations")
def list_revocations() -> dict[str, Any]:
    return {"ok": True, "notices": material_workflow.list_notices()}


@router.get("/regulatory/revocations/{revoke_no}")
@router.get("/regulator/revocations/{revoke_no}")
def trace_revocation(revoke_no: str) -> dict[str, Any]:
    try:
        return material_workflow.trace_revocation(revoke_no=revoke_no)
    except WorkflowError as exc:
        return _error(exc)  # type: ignore[return-value]


# ------------------------------------------------------- 开采方案选材留证
@router.post("/plans/{plan_id}/material-confirmation")
@router.post("/plans/{plan_id}/confirm-materials")
def confirm_plan_materials(plan_id: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    body = payload or {}
    try:
        return material_workflow.confirm_plan_materials(
            plan_id,
            criteria=body.get("criteria") or body.get("filters") or body.get("query") or body,
            receipt_no=body.get("receipt_no") or body.get("收件号"),
            confirmed_by=body.get("confirmed_by") or body.get("确认人"),
        )
    except WorkflowError as exc:
        return _error(exc)  # type: ignore[return-value]


@router.get("/plans/{plan_id}/evidence")
def list_plan_evidence(plan_id: int) -> dict[str, Any]:
    return {"ok": True, "plan_id": plan_id, "usages": material_workflow.list_usages(plan_id)}
