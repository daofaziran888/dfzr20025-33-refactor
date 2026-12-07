"""资料收件—签收—撤发—复核—重新取件—监管回查—方案选材留证领域服务。

业务主线（与资料筛选契约共用同一套匹配语义）：

1. 备案员按 ``矿种=钼矿&status=已确认`` 筛选储量台账，签收一份供开采方案
   使用的储量资料，生成**原收件号**与已受理证据快照；许可决定尚未签发。
2. 另一经办更正台账中的一笔并发出**撤发通知**：旧收件材料对“新用途”
   立即失效（明确拒绝旧文件），但已受理证据快照仍可支撑审批员按原收件号
   继续复核；撤发范围与实际办理责任可被监管端回查。
3. 撤发后才新收件的申请使用**新收件号**继续；更早之前已获准的审批与
   已留存的选材证据保持原事实，不被撤发改写。
4. 跟进人按原收件号重试可恢复该案件当前的具体待办（继续核验 / 重新取件）。
5. 开采方案确认时，用与列表/导出相同的筛选契约取得匹配台账记录来选材，
   并把实际用过的储量行快照作为证据持久留存。

状态保存在独立的 SQLite（``MATERIAL_DB``，默认 ``runtime/material_workflow.sqlite3``），
写事务使用 ``BEGIN IMMEDIATE``，多实例/多进程交替读取时彼此可见、写不互相覆盖。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from app.filters import (
    FILTER_CONTRACT,
    FILTER_CONTRACT_VERSION,
    ResourceFilter,
    apply_resource_filters,
    read_resource_filter,
)
from app.store import store


WORKFLOW_DB_ENV = "MATERIAL_DB"
DEFAULT_WORKFLOW_DB = "runtime/material_workflow.sqlite3"
WORKFLOW_MODULE = "material_workflow"

# 案件阶段
STAGE_RECEIVED = "已收件"
STAGE_SIGNED = "已签收"
STAGE_REVIEWING = "核验中"
STAGE_REVOKED = "已撤发"
STAGE_REINTAKE = "重新取件"
STAGE_ISSUED = "已签发"

TODO_VERIFY = "核验储量资料"
TODO_REINTAKE = "重新取件"


class WorkflowError(Exception):
    """业务规则拒绝；``status_code`` 映射为 HTTP 状态码。"""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 409,
        extra: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.extra = extra or {}


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _pick(data: Mapping[str, Any], *names: str, default: Any = None) -> Any:
    """从请求字典里按多个可能的键名取值（兼容中英文参数写法）。"""
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    return default


def build_selection(
    criteria: Mapping[str, Any] | ResourceFilter | None,
    list_fields: Sequence[str] | None = None,
) -> ResourceFilter:
    """把调用方给出的筛选条件统一成共用 ``ResourceFilter``。

    支持：

    * 已经构造好的 ``ResourceFilter``；
    * ``{"field_filters": {...}, "keyword": ..., "status": ...}``；
    * ``{"filters": {...}, "keyword": ..., "status": ...}``；
    * ``{"query": {"矿种": "钼矿", "status": "已确认"}}`` 或查询串；
    * 直接的参数映射 ``{"矿种": "钼矿", "status": "已确认"}``。

    ``query``/直接映射里的 ``keyword``、``status`` 会像 HTTP 入口一样被
    抽出来按既有语义（keyword 搜首字段、status 精确匹配）处理，不会被当成
    业务字段。
    """
    fields = list(list_fields or [])
    if isinstance(criteria, ResourceFilter):
        return criteria

    data = dict(criteria or {})
    explicit_keyword = data.get("keyword")
    explicit_status = data.get("status")

    if isinstance(data.get("field_filters"), Mapping):
        field_filters = {
            str(k): str(v) for k, v in data["field_filters"].items() if v is not None
        }
        return ResourceFilter(
            field_filters=field_filters,
            keyword=explicit_keyword,
            status=explicit_status,
        )
    if isinstance(data.get("filters"), Mapping):
        field_filters = {str(k): str(v) for k, v in data["filters"].items() if v is not None}
        return ResourceFilter(
            field_filters=field_filters,
            keyword=explicit_keyword,
            status=explicit_status,
        )

    if isinstance(data.get("query"), (Mapping, str)):
        params: Any = data["query"]
    else:
        # 直接参数映射；保留 keyword/status 键以便抽取，契约读取时会忽略它们。
        params = data

    if isinstance(params, str):
        from starlette.datastructures import QueryParams

        params = QueryParams(params)

    param_items = list(params.items()) if hasattr(params, "items") else list(params)
    param_map = {str(k): v for k, v in param_items}
    keyword = explicit_keyword if explicit_keyword is not None else param_map.get("keyword")
    status = explicit_status if explicit_status is not None else param_map.get("status")
    return read_resource_filter(params, fields, keyword=keyword, status=status)


class MaterialWorkflow:
    """资料案件、撤发通知、选材证据与事件的持久化工作流。"""

    def __init__(self) -> None:
        self._schema_ready = False

    # ------------------------------------------------------------------ store
    def _db_path(self) -> Path:
        return Path(os.environ.get(WORKFLOW_DB_ENV, DEFAULT_WORKFLOW_DB))

    @contextmanager
    def database(self):
        path = self._db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS receipts ("
                    "receipt_no TEXT PRIMARY KEY, payload TEXT NOT NULL, "
                    "updated_at REAL NOT NULL)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS notices ("
                    "revoke_no TEXT PRIMARY KEY, receipt_no TEXT NOT NULL, "
                    "payload TEXT NOT NULL, created_at REAL NOT NULL)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS usages ("
                    "usage_no TEXT PRIMARY KEY, plan_id INTEGER, "
                    "receipt_no TEXT, payload TEXT NOT NULL, created_at REAL NOT NULL)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS events ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, "
                    "time_text TEXT NOT NULL, kind TEXT NOT NULL, ref TEXT, "
                    "payload TEXT NOT NULL)"
                )
                conn.execute("BEGIN IMMEDIATE")
                yield conn
        finally:
            conn.close()

    def _connect_read(self) -> sqlite3.Connection:
        path = self._db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE IF NOT EXISTS receipts ("
            "receipt_no TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at REAL NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS notices ("
            "revoke_no TEXT PRIMARY KEY, receipt_no TEXT NOT NULL, "
            "payload TEXT NOT NULL, created_at REAL NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS usages ("
            "usage_no TEXT PRIMARY KEY, plan_id INTEGER, receipt_no TEXT, "
            "payload TEXT NOT NULL, created_at REAL NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS events ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, "
            "time_text TEXT NOT NULL, kind TEXT NOT NULL, ref TEXT, payload TEXT NOT NULL)"
        )
        return conn

    @staticmethod
    def _dump(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False)

    @staticmethod
    def _load(text: str) -> Any:
        return json.loads(text)

    def _record_event(self, conn: sqlite3.Connection, kind: str, ref: str | None, payload: dict) -> None:
        conn.execute(
            "INSERT INTO events(at, time_text, kind, ref, payload) VALUES (?,?,?,?,?)",
            (time.time(), now_text(), kind, ref, self._dump(payload)),
        )

    def _save_receipt(self, conn: sqlite3.Connection, case: dict) -> None:
        case["updated_at"] = now_text()
        conn.execute(
            "INSERT INTO receipts(receipt_no, payload, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(receipt_no) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at",
            (case["receipt_no"], self._dump(case), time.time()),
        )

    def _save_notice(self, conn: sqlite3.Connection, notice: dict) -> None:
        conn.execute(
            "INSERT INTO notices(revoke_no, receipt_no, payload, created_at) VALUES (?,?,?,?) "
            "ON CONFLICT(revoke_no) DO UPDATE SET payload=excluded.payload",
            (notice["revoke_no"], notice["receipt_no"], self._dump(notice), time.time()),
        )

    def _save_usage(self, conn: sqlite3.Connection, usage: dict) -> None:
        conn.execute(
            "INSERT INTO usages(usage_no, plan_id, receipt_no, payload, created_at) VALUES (?,?,?,?,?) "
            "ON CONFLICT(usage_no) DO UPDATE SET payload=excluded.payload",
            (
                usage["usage_no"],
                usage.get("plan_id"),
                usage.get("receipt_no"),
                self._dump(usage),
                time.time(),
            ),
        )

    # ------------------------------------------------------------- ledger help
    def _reserve_fields(self) -> list[str]:
        from app.services import service_for

        service = service_for("reserve")
        return list(service.LIST_FIELDS) if service else [
            "矿区编号", "矿种", "探明储量", "可采储量", "评估日期", "评估机构", "有效期"
        ]

    def _resolve_ledger_entry(
        self,
        module: str,
        entry_id: Any = None,
        mine_code: Any = None,
        mineral: Any = None,
    ) -> dict[str, Any] | None:
        rows = store.rows(module)
        if entry_id is not None and str(entry_id) != "":
            try:
                target_id = int(entry_id)
            except (TypeError, ValueError):
                target_id = entry_id
            row = next((r for r in rows if r.get("id") == target_id), None)
            if row:
                return row
        if mine_code:
            matches = [r for r in rows if str(r.get("矿区编号", "")) == str(mine_code).strip()]
            if mineral:
                narrowed = [r for r in matches if str(mineral) in str(r.get("矿种", ""))]
                if narrowed:
                    matches = narrowed
            if matches:
                return sorted(matches, key=lambda r: int(r.get("id", 0)))[-1]
        if mineral:
            matches = [r for r in rows if str(mineral) in str(r.get("矿种", ""))]
            if matches:
                return sorted(matches, key=lambda r: int(r.get("id", 0)))[-1]
        return None

    # ----------------------------------------------------------------- queries
    def get_receipt(self, receipt_no: str) -> dict[str, Any] | None:
        if not receipt_no:
            return None
        conn = self._connect_read()
        try:
            row = conn.execute(
                "SELECT payload FROM receipts WHERE receipt_no=?", (str(receipt_no),)
            ).fetchone()
            return self._load(row["payload"]) if row else None
        finally:
            conn.close()

    def require_receipt(self, receipt_no: str) -> dict[str, Any]:
        case = self.get_receipt(receipt_no)
        if case is None:
            raise WorkflowError(
                "RECEIPT_NOT_FOUND", f"收件号 {receipt_no} 不存在，请先登记收件", 404
            )
        return case

    def list_receipts(self) -> list[dict[str, Any]]:
        conn = self._connect_read()
        try:
            rows = conn.execute("SELECT payload FROM receipts ORDER BY rowid").fetchall()
            return [self._load(r["payload"]) for r in rows]
        finally:
            conn.close()

    def get_notice(self, revoke_no: str) -> dict[str, Any] | None:
        conn = self._connect_read()
        try:
            row = conn.execute(
                "SELECT payload FROM notices WHERE revoke_no=?", (str(revoke_no),)
            ).fetchone()
            return self._load(row["payload"]) if row else None
        finally:
            conn.close()

    def latest_notice_for(self, receipt_no: str) -> dict[str, Any] | None:
        conn = self._connect_read()
        try:
            row = conn.execute(
                "SELECT payload FROM notices WHERE receipt_no=? ORDER BY rowid DESC LIMIT 1",
                (str(receipt_no),),
            ).fetchone()
            return self._load(row["payload"]) if row else None
        finally:
            conn.close()

    def list_notices(self) -> list[dict[str, Any]]:
        conn = self._connect_read()
        try:
            rows = conn.execute("SELECT payload FROM notices ORDER BY rowid").fetchall()
            return [self._load(r["payload"]) for r in rows]
        finally:
            conn.close()

    def list_usages(self, plan_id: int | None = None) -> list[dict[str, Any]]:
        conn = self._connect_read()
        try:
            if plan_id is None:
                rows = conn.execute("SELECT payload FROM usages ORDER BY rowid").fetchall()
            else:
                rows = conn.execute(
                    "SELECT payload FROM usages WHERE plan_id=? ORDER BY rowid", (int(plan_id),)
                ).fetchall()
            return [self._load(r["payload"]) for r in rows]
        finally:
            conn.close()

    def list_events(self, ref: str | None = None) -> list[dict[str, Any]]:
        conn = self._connect_read()
        try:
            if ref is None:
                rows = conn.execute("SELECT payload, time_text, kind, ref FROM events ORDER BY id").fetchall()
            else:
                rows = conn.execute(
                    "SELECT payload, time_text, kind, ref FROM events WHERE ref=? ORDER BY id",
                    (str(ref),),
                ).fetchall()
            return [
                {"time": r["time_text"], "kind": r["kind"], "ref": r["ref"], **self._load(r["payload"])}
                for r in rows
            ]
        finally:
            conn.close()

    def reset(self) -> None:
        """清空工作流数据（仅用于测试隔离）。"""
        path = self._db_path()
        conn = sqlite3.connect(path, timeout=10)
        try:
            with conn:
                conn.execute("DROP TABLE IF EXISTS receipts")
                conn.execute("DROP TABLE IF EXISTS notices")
                conn.execute("DROP TABLE IF EXISTS usages")
                conn.execute("DROP TABLE IF EXISTS events")
        finally:
            conn.close()

    # --------------------------------------------------------------- helpers
    @staticmethod
    def _new_no(prefix: str) -> str:
        return f"{prefix}-{datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:8].upper()}"

    @staticmethod
    def _todo(case: dict, kind: str, *, title: str, assignee: str | None, extra: dict | None = None) -> dict:
        todo = {
            "todo_no": f"TODO-{uuid.uuid4().hex[:10].upper()}",
            "kind": kind,
            "title": title,
            "assignee": assignee or "跟进人",
            "status": "待办",
            "retries": 0,
            "created_at": now_text(),
            "updated_at": now_text(),
        }
        if extra:
            todo.update(extra)
        return todo

    @staticmethod
    def _upsert_todo(case: dict, kind: str, todo: dict) -> dict:
        todos = case.setdefault("todos", [])
        for index, existing in enumerate(todos):
            if existing.get("kind") == kind:
                # 恢复既有具体待办，保留 todo_no 与历史重试次数。
                todo["todo_no"] = existing.get("todo_no") or todo["todo_no"]
                todo["retries"] = int(existing.get("retries", 0)) + int(todo.get("retries", 0))
                todo["created_at"] = existing.get("created_at", todo["created_at"])
                todos[index] = todo
                return todo
        todos.append(todo)
        return todo

    # ------------------------------------------------------------- receipt API
    def receive_receipt(self, data: Mapping[str, Any]) -> dict[str, Any]:
        """登记一笔资料收件（可由备案员/旧客户端以原参数发起）。"""
        module = str(_pick(data, "module", "模块", default="reserve") or "reserve")
        receipt_no = _pick(data, "receipt_no", "收件号", "原收件号")
        entry_id = _pick(data, "entry_id", "记录id", "台账id")
        mine_code = _pick(data, "mine_code", "矿区编号")
        mineral = _pick(data, "mineral", "矿种")
        applicant = _pick(data, "applicant", "申请单位", "申请人")
        clerk = _pick(data, "clerk", "备案员", "登记人", "received_by")
        plan_id = _pick(data, "plan_id", "方案id", "planId")
        purpose = _pick(data, "purpose", "用途")
        note = _pick(data, "note", "备注", "remark")

        if receipt_no:
            existing = self.get_receipt(str(receipt_no))
            if existing is not None:
                # 同收件号重放：返回原记录（幂等）；若本次明确指向另一笔
                # 台账记录，则按编号冲突拒绝。
                candidate = self._resolve_ledger_entry(module, entry_id, mine_code, mineral)
                if candidate is not None and existing.get("entry_id") not in (
                    None, candidate.get("id")
                ):
                    raise WorkflowError(
                        "RECEIPT_EXISTS",
                        f"收件号 {receipt_no} 已对应另一笔台账记录",
                        409,
                        extra={"receipt_no": str(receipt_no)},
                    )
                return {"ok": True, "replayed": True, "receipt": existing}
            receipt_no = str(receipt_no)
        else:
            receipt_no = self._new_no("SJ")

        entry = self._resolve_ledger_entry(module, entry_id, mine_code, mineral)
        if entry is None:
            raise WorkflowError(
                "LEDGER_RECORD_NOT_FOUND",
                f"台账中找不到 module={module}、矿区编号={mine_code}、矿种={mineral} 的记录",
                404,
            )

        case = {
            "receipt_no": receipt_no,
            "module": module,
            "entry_id": entry.get("id"),
            "mine_code": entry.get("矿区编号"),
            "mineral": entry.get("矿种"),
            "applicant": applicant,
            "clerk": clerk,
            "stage": STAGE_RECEIVED,
            "permit_decision": "未签发",
            "ledger_snapshot": json.loads(self._dump(entry)),
            "evidence": None,
            "evidence_status": "未签收",
            "signed_by": None,
            "signed_at": None,
            "purpose": purpose,
            "plan_id": plan_id,
            "revoke_no": None,
            "old_material_blocked": False,
            "new_receipt_no": None,
            "old_receipt_no": None,
            "handlers": {"备案员": clerk},
            "todos": [],
            "remarks": [note] if note else [],
            "created_at": now_text(),
            "updated_at": now_text(),
        }
        with self.database() as conn:
            self._save_receipt(conn, case)
            self._record_event(conn, "收件登记", receipt_no, {
                "module": module, "entry_id": entry.get("id"),
                "mine_code": entry.get("矿区编号"), "mineral": entry.get("矿种"),
            })
        return {"ok": True, "replayed": False, "receipt": case}

    def sign_receipt(
        self,
        receipt_no: str,
        *,
        signed_by: str,
        purpose: str | None = None,
        plan_id: Any = None,
        approver: str | None = None,
        follower: str | None = None,
        remark: str | None = None,
    ) -> dict[str, Any]:
        """备案员签收储量资料，固化实际受理的储量证据；许可决定仍未签发。"""
        case = self.require_receipt(receipt_no)
        if case.get("stage") == STAGE_SIGNED and case.get("evidence"):
            return {"ok": True, "replayed": True, "receipt": case}

        entry = store.find(case["module"], int(case["entry_id"])) if case.get("entry_id") is not None else None
        if entry is None:
            entry = self._resolve_ledger_entry(
                case["module"], case.get("entry_id"), case.get("mine_code"), case.get("mineral")
            )
        if entry is None:
            raise WorkflowError("LEDGER_RECORD_ARCHIVED", "签收所指台账记录已不存在或已归档", 409)

        case["stage"] = STAGE_SIGNED
        case["permit_decision"] = "未签发"
        case["signed_by"] = signed_by
        case["signed_at"] = now_text()
        if purpose:
            case["purpose"] = purpose
        if plan_id is not None:
            case["plan_id"] = plan_id
        # 签收时点的台账行就是“已受理证据”，后续更正/撤发都不改变这份快照。
        case["evidence"] = json.loads(self._dump(entry))
        case["evidence_status"] = "已受理"
        case.setdefault("handlers", {})["签收人"] = signed_by
        if approver:
            case["handlers"]["审批员"] = approver
        if follower:
            case["handlers"]["跟进人"] = follower
        if remark:
            case.setdefault("remarks", []).append(remark)
        todo = self._todo(
            case,
            TODO_VERIFY,
            title=f"审批员按原收件号 {receipt_no} 核验已签收的{case.get('mineral', '储量')}资料（许可决定尚未签发）",
            assignee=approver or "审批员",
            extra={"entry_id": case.get("entry_id")},
        )
        self._upsert_todo(case, TODO_VERIFY, todo)

        with self.database() as conn:
            self._save_receipt(conn, case)
            self._record_event(conn, "资料签收", receipt_no, {
                "signed_by": signed_by, "plan_id": case.get("plan_id"),
                "evidence_entry_id": entry.get("id"),
            })
        return {"ok": True, "replayed": False, "receipt": case}

    # ------------------------------------------------------------- revocation
    def _resolve_scope(
        self,
        case: dict,
        explicit_scope: list[Any] | None,
        scope_filters: Mapping[str, Any] | ResourceFilter | None,
    ) -> list[dict[str, Any]]:
        scope: list[dict[str, Any]] = []
        seen: set[str] = set()

        def add(item: dict[str, Any]) -> None:
            key = str(item.get("kind")) + ":" + str(item.get("ref"))
            if key not in seen:
                seen.add(key)
                scope.append(item)

        target = {
            "kind": "receipt",
            "ref": case["receipt_no"],
            "receipt_no": case["receipt_no"],
            "module": case.get("module"),
            "entry_id": case.get("entry_id"),
            "mine_code": case.get("mine_code"),
            "mineral": case.get("mineral"),
            "stage": case.get("stage"),
            "role": "被撤发的签收资料",
        }
        add(target)

        # 同一台账记录/同一矿区的其他收件与已留存选材证据都在撤发范围内。
        for other in self.list_receipts():
            if other["receipt_no"] == case["receipt_no"]:
                continue
            if other.get("entry_id") == case.get("entry_id") or (
                case.get("mine_code") and other.get("mine_code") == case.get("mine_code")
            ):
                add({
                    "kind": "receipt", "ref": other["receipt_no"],
                    "receipt_no": other["receipt_no"], "entry_id": other.get("entry_id"),
                    "mine_code": other.get("mine_code"), "mineral": other.get("mineral"),
                    "stage": other.get("stage"), "role": "同范围收件",
                })
        for usage in self.list_usages():
            ev = usage.get("used_evidence") or {}
            if usage.get("used_entry_id") == case.get("entry_id") or (
                case.get("mine_code") and ev.get("矿区编号") == case.get("mine_code")
            ):
                add({
                    "kind": "evidence_usage", "ref": usage["usage_no"],
                    "usage_no": usage["usage_no"], "plan_id": usage.get("plan_id"),
                    "entry_id": usage.get("used_entry_id"),
                    "mine_code": ev.get("矿区编号"), "mineral": ev.get("矿种"),
                    "role": "已用于开采方案的储量证据",
                })

        for ref in explicit_scope or []:
            if isinstance(ref, str):
                add({"kind": "scope_ref", "ref": ref, "role": "监管指定范围"})
            elif isinstance(ref, Mapping):
                item = dict(ref)
                item.setdefault("kind", "scope_item")
                item.setdefault("ref", ref.get("receipt_no") or ref.get("revoke_no")
                                or ref.get("entry_id") or ref.get("mine_code") or uuid.uuid4().hex[:8])
                item["role"] = item.get("role") or "监管指定范围"
                add(item)

        if scope_filters is not None:
            selection = build_selection(scope_filters, self._reserve_fields())
            matched = apply_resource_filters(
                store.rows(case.get("module", "reserve")),
                selection,
                list_fields=self._reserve_fields(),
            )
            for row in matched:
                add({
                    "kind": "ledger_record", "ref": f"reserve:{row.get('id')}",
                    "module": case.get("module", "reserve"), "entry_id": row.get("id"),
                    "mine_code": row.get("矿区编号"), "mineral": row.get("矿种"),
                    "status": row.get("status"), "role": "按筛选契约命中的台账记录",
                })
        return scope

    def revoke_receipt(
        self,
        receipt_no: str,
        *,
        operator: str,
        reason: str,
        correction: Mapping[str, Any] | None = None,
        issued_by: str = "监管端",
        revoke_no: str | None = None,
        scope: list[Any] | None = None,
        scope_filters: Mapping[str, Any] | ResourceFilter | None = None,
        follower: str | None = None,
        approver: str | None = None,
    ) -> dict[str, Any]:
        """另一经办更正一笔并发出撤发通知；监管端随后可回查范围与责任。"""
        case = self.require_receipt(receipt_no)
        if case.get("revoke_no"):
            notice = self.get_notice(case["revoke_no"])
            return {"ok": True, "replayed": True, "case": case, "notice": notice}

        correction_record = None
        if correction:
            field = str(_pick(correction, "field", "字段", "name") or "")
            new_value = _pick(correction, "value", "after", "new_value")
            if not field:
                raise WorkflowError("CORRECTION_FIELD_REQUIRED", "更正必须指定字段名", 400)
            module = case.get("module", "reserve")
            with store.edit(module):
                records = store.rows(module)
                row = next((r for r in records if r.get("id") == case.get("entry_id")), None)
                if row is None:
                    raise WorkflowError("LEDGER_RECORD_ARCHIVED", "待更正台账记录不存在", 409)
                before = row.get(field)
                if "before" in correction and correction.get("before") is not None:
                    before = correction.get("before")
                row[field] = new_value
                correction_record = {
                    "field": field, "before": before, "after": new_value,
                    "operator": operator, "at": now_text(), "reason": reason,
                }
                row.setdefault("corrections", []).append(correction_record)

        revoke_no = revoke_no or self._new_no("CF")
        scope_items = self._resolve_scope(case, scope, scope_filters)

        handlers = dict(case.get("handlers") or {})
        if follower:
            handlers["跟进人"] = follower
        if approver:
            handlers["审批员"] = approver
        case["handlers"] = handlers

        responsibility = [
            {"role": "签收人", "name": handlers.get("签收人") or case.get("signed_by") or "未登记",
             "action": "签收储量资料并固化受理证据", "at": case.get("signed_at")},
            {"role": "跟进人", "name": handlers.get("跟进人") or "未登记",
             "action": "跟进资料核验与重新取件", "at": now_text()},
            {"role": "审批员", "name": handlers.get("审批员") or approver or "未登记",
             "action": "按原收件号继续核验", "at": None},
            {"role": "撤发经办人", "name": operator,
             "action": f"更正台账记录并发出撤发通知：{reason}", "at": now_text()},
            {"role": "监管签发方", "name": issued_by,
             "action": "签发撤发通知并保留范围/责任回查", "at": now_text()},
        ]

        notice = {
            "revoke_no": revoke_no,
            "receipt_no": receipt_no,
            "status": "已发出",
            "reason": reason,
            "correction": correction_record,
            "issued_by": issued_by,
            "operator": operator,
            "issued_at": now_text(),
            "scope": scope_items,
            "scope_count": len(scope_items),
            "scope_criteria": (
                build_selection(scope_filters, self._reserve_fields()).criteria()
                if scope_filters is not None else None
            ),
            "responsibility": responsibility,
            "contract": f"{FILTER_CONTRACT}/{FILTER_CONTRACT_VERSION}",
        }

        # 旧收件材料对新用途立即禁用；已受理证据快照保留，仍可复核。
        case["stage"] = STAGE_REVOKED
        case["revoke_no"] = revoke_no
        case["old_material_blocked"] = True
        case["updated_at"] = now_text()
        reintake_todo = self._todo(
            case,
            TODO_REINTAKE,
            title=f"撤发 {revoke_no} 后按范围重新取件（原收件号 {receipt_no} 仍可重试恢复本待办）",
            assignee=follower or handlers.get("跟进人") or "跟进人",
            extra={"revoke_no": revoke_no, "new_receipt_no": case.get("new_receipt_no")},
        )
        self._upsert_todo(case, TODO_REINTAKE, reintake_todo)

        with self.database() as conn:
            self._save_notice(conn, notice)
            self._save_receipt(conn, case)
            self._record_event(conn, "发出撤发通知", revoke_no, {
                "receipt_no": receipt_no, "operator": operator, "issued_by": issued_by,
                "scope_count": len(scope_items), "correction": correction_record,
            })
            self._record_event(conn, "撤发关联收件", receipt_no, {"revoke_no": revoke_no})
        return {"ok": True, "replayed": False, "case": case, "notice": notice}

    # ------------------------------------------------------------- verification
    def verify_receipt(self, receipt_no: str, *, approver: str | None = None) -> dict[str, Any]:
        """审批员只提交原收件号即可继续核验；返回证据、撤发与待办全貌。"""
        case = self.require_receipt(receipt_no)
        if approver:
            case.setdefault("handlers", {})["审批员"] = approver
            for todo in case.get("todos", []):
                if todo.get("kind") == TODO_VERIFY:
                    todo["assignee"] = approver
            with self.database() as conn:
                self._save_receipt(conn, case)

        notice = self.get_notice(case["revoke_no"]) if case.get("revoke_no") else self.latest_notice_for(receipt_no)
        evidence = case.get("evidence")
        view = {
            "ok": True,
            "receipt_no": receipt_no,
            "stage": case.get("stage"),
            "permit_decision": case.get("permit_decision"),
            "module": case.get("module"),
            "entry_id": case.get("entry_id"),
            "mine_code": case.get("mine_code"),
            "mineral": case.get("mineral"),
            "accepted_evidence": evidence,
            "evidence_reviewable": bool(evidence),
            "evidence_status": case.get("evidence_status"),
            "revoked": bool(case.get("revoke_no")),
            "revocation": notice,
            "old_file_usable": not case.get("old_material_blocked", False),
            "old_material_blocked": bool(case.get("old_material_blocked")),
            "new_receipt_no": case.get("new_receipt_no"),
            "todos": case.get("todos", []),
            "handlers": case.get("handlers", {}),
            "next_actions": self._next_actions(case),
        }
        with self.database() as conn:
            self._record_event(conn, "审批员按原收件号核验", receipt_no, {
                "approver": approver, "stage": case.get("stage"),
                "evidence_reviewable": view["evidence_reviewable"],
                "revoked": view["revoked"],
            })
        return view

    @staticmethod
    def _next_actions(case: dict) -> list[str]:
        actions = []
        if case.get("evidence"):
            actions.append("可继续使用已受理证据复核并签发许可决定")
        if case.get("revoke_no"):
            actions.append(f"旧文件已随撤发 {case['revoke_no']} 禁用，新用途须使用新收件号")
            if case.get("new_receipt_no"):
                actions.append(f"新收件号 {case['new_receipt_no']} 可继续办理")
            else:
                actions.append("可由跟进人按原收件号重试恢复「重新取件」待办")
        if case.get("stage") == STAGE_SIGNED and case.get("permit_decision") == "未签发":
            actions.append("签收后尚未签发许可决定，核验通过后可签发")
        return actions

    # ------------------------------------------------------------------ retry
    def retry_receipt(
        self,
        receipt_no: str,
        *,
        follower: str | None = None,
        kind: str | None = None,
    ) -> dict[str, Any]:
        """跟进人按原收件号重试：恢复该案件当前的具体待办（幂等）。"""
        case = self.require_receipt(receipt_no)
        if follower:
            case.setdefault("handlers", {})["跟进人"] = follower

        if kind is None:
            kind = TODO_REINTAKE if case.get("revoke_no") else TODO_VERIFY
        titles = {
            TODO_VERIFY: f"审批员按原收件号 {receipt_no} 继续核验已受理储量证据",
            TODO_REINTAKE: f"按撤发范围重新取件（原收件号 {receipt_no}）",
        }
        todos = case.setdefault("todos", [])
        todo = next((item for item in todos if item.get("kind") == kind), None)
        if todo is None:
            todo = self._todo(
                case,
                kind,
                title=titles.get(kind, f"按原收件号 {receipt_no} 恢复待办：{kind}"),
                assignee=follower or case.get("handlers", {}).get("跟进人") or "跟进人",
                extra={
                    "revoke_no": case.get("revoke_no"),
                    "new_receipt_no": case.get("new_receipt_no"),
                    "entry_id": case.get("entry_id"),
                },
            )
            todos.append(todo)
        else:
            # 原地恢复既有具体待办：保留 todo_no/标题/创建时间，只累加重试次数。
            todo["retries"] = int(todo.get("retries", 0)) + 1
            todo["status"] = "已恢复"
            todo["assignee"] = (
                follower
                or todo.get("assignee")
                or case.get("handlers", {}).get("跟进人")
                or "跟进人"
            )
            todo["recovered_at"] = now_text()
            todo["updated_at"] = now_text()
            todo["revoke_no"] = case.get("revoke_no")
            todo["new_receipt_no"] = case.get("new_receipt_no")
            todo["entry_id"] = case.get("entry_id")

        with self.database() as conn:
            self._save_receipt(conn, case)
            self._record_event(conn, "按原号重试恢复待办", receipt_no, {
                "todo_kind": kind, "todo_no": todo["todo_no"],
                "retries": todo["retries"], "follower": follower,
            })
        return {
            "ok": True,
            "recovered": True,
            "receipt_no": receipt_no,
            "stage": case.get("stage"),
            "todo": todo,
            "todos": case.get("todos", []),
        }

    # -------------------------------------------------------------- reintake
    def reintake(
        self,
        old_receipt_no: str,
        *,
        new_receipt_no: str | None = None,
        entry_id: Any = None,
        operator: str | None = None,
        follower: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """撤发后重新收件：生成新收件号；旧号继续可查但旧文件不得再用。"""
        old = self.require_receipt(old_receipt_no)
        if not old.get("revoke_no"):
            raise WorkflowError(
                "REINTAKE_WITHOUT_REVOCATION",
                f"收件号 {old_receipt_no} 尚未撤发，无需重新取件",
                409,
            )
        if old.get("new_receipt_no"):
            return {"ok": True, "replayed": True, "old_receipt": old,
                    "new_receipt": self.get_receipt(old["new_receipt_no"])}

        module = old.get("module", "reserve")
        entry = self._resolve_ledger_entry(module, entry_id, old.get("mine_code"), old.get("mineral"))
        if entry is None:
            raise WorkflowError("LEDGER_RECORD_NOT_FOUND", "重新取件对应的台账记录不存在", 404)

        new_no = new_receipt_no or self._new_no("XJ")
        if self.get_receipt(str(new_no)) is not None:
            raise WorkflowError("RECEIPT_EXISTS", f"新收件号 {new_no} 已存在", 409)

        new_case = {
            "receipt_no": str(new_no),
            "module": module,
            "entry_id": entry.get("id"),
            "mine_code": entry.get("矿区编号"),
            "mineral": entry.get("矿种"),
            "applicant": old.get("applicant"),
            "clerk": operator or old.get("handlers", {}).get("备案员"),
            "stage": STAGE_RECEIVED,
            "permit_decision": "未签发",
            "ledger_snapshot": json.loads(self._dump(entry)),
            "evidence": None,
            "evidence_status": "新收件待签收",
            "signed_by": None,
            "signed_at": None,
            "purpose": old.get("purpose"),
            "plan_id": old.get("plan_id"),
            "revoke_no": None,
            "old_material_blocked": False,
            "new_receipt_no": None,
            "old_receipt_no": old_receipt_no,
            "handlers": {"备案员": operator or old.get("handlers", {}).get("备案员"),
                         "跟进人": follower or old.get("handlers", {}).get("跟进人")},
            "todos": [],
            "remarks": [f"撤发 {old.get('revoke_no')} 后重新取件：{reason}" if reason else "撤发后重新取件"],
            "created_at": now_text(),
            "updated_at": now_text(),
        }
        old["new_receipt_no"] = str(new_no)
        old["stage"] = STAGE_REINTAKE
        for todo in old.get("todos", []):
            if todo.get("kind") == TODO_REINTAKE:
                todo["new_receipt_no"] = str(new_no)
                todo["title"] = f"重新取件已生成新收件号 {new_no}，跟进核验新资料"
        with self.database() as conn:
            self._save_receipt(conn, new_case)
            self._save_receipt(conn, old)
            self._record_event(conn, "撤发后重新收件", str(new_no), {
                "old_receipt_no": old_receipt_no, "revoke_no": old.get("revoke_no"),
                "entry_id": entry.get("id"), "operator": operator,
            })
            self._record_event(conn, "原收件关联新收件", old_receipt_no, {"new_receipt_no": str(new_no)})
        return {"ok": True, "replayed": False, "old_receipt": old, "new_receipt": new_case}

    # --------------------------------------------------------- guarded usage
    def require_usable_material(self, receipt_no: str, *, purpose: str | None = None) -> dict[str, Any]:
        """取用旧文件的统一守卫：撤发后的旧收件明确拒绝，新收件放行。"""
        case = self.require_receipt(receipt_no)
        if case.get("old_material_blocked") or case.get("revoke_no"):
            notice = self.get_notice(case["revoke_no"]) if case.get("revoke_no") else None
            new_no = case.get("new_receipt_no")
            hint = f"请改用撤发后新收件号 {new_no}" if new_no else "请先走重新取件流程取得新收件号"
            raise WorkflowError(
                "OLD_RECEIPT_REVOKED",
                f"原收件号 {receipt_no} 的旧储量文件已随撤发通知 "
                f"{case.get('revoke_no') or ''} 失效，禁止用于{purpose or '本次办理'}；{hint}。",
                409,
                extra={
                    "receipt_no": receipt_no,
                    "revoke_no": case.get("revoke_no"),
                    "new_receipt_no": new_no,
                    "notice": notice,
                },
            )
        evidence = case.get("evidence") or case.get("ledger_snapshot")
        with self.database() as conn:
            self._record_event(conn, "取用储量证据", receipt_no, {"purpose": purpose})
        return {"ok": True, "receipt_no": receipt_no, "evidence": evidence, "case": case}

    # ----------------------------------------------------------------- trace
    def trace_revocation(
        self, *, revoke_no: str | None = None, receipt_no: str | None = None
    ) -> dict[str, Any]:
        """监管端回查撤发范围与实际办理责任（含事件时间线）。"""
        notice = None
        if revoke_no:
            notice = self.get_notice(str(revoke_no))
            if notice is None:
                raise WorkflowError("REVOCATION_NOT_FOUND", f"撤发通知 {revoke_no} 不存在", 404)
        elif receipt_no:
            notice = self.latest_notice_for(str(receipt_no))
            if notice is None:
                raise WorkflowError("REVOCATION_NOT_FOUND", f"收件号 {receipt_no} 没有撤发通知", 404)
        else:
            raise WorkflowError("TRACE_PARAM_REQUIRED", "请提供 revoke_no 或 receipt_no", 400)

        case = self.get_receipt(notice["receipt_no"])
        refs = [notice["revoke_no"], notice["receipt_no"]]
        if case and case.get("new_receipt_no"):
            refs.append(case["new_receipt_no"])
        timeline: list[dict[str, Any]] = []
        for ref in refs:
            for event in self.list_events(ref):
                timeline.append(event)
        timeline.sort(key=lambda e: e.get("time", ""))
        return {
            "ok": True,
            "notice": notice,
            "scope": notice.get("scope", []),
            "scope_count": notice.get("scope_count", len(notice.get("scope", []))),
            "responsibility": notice.get("responsibility", []),
            "receipt": case,
            "timeline": timeline,
        }

    # ------------------------------------------------------- plan evidence
    def confirm_plan_materials(
        self,
        plan_id: int,
        *,
        criteria: Mapping[str, Any] | ResourceFilter | None = None,
        selection: ResourceFilter | None = None,
        receipt_no: str | None = None,
        confirmed_by: str | None = None,
    ) -> dict[str, Any]:
        """开采方案确认选材：用共用筛选契约取匹配台账记录，留存实际证据。"""
        plan = store.find("plan", int(plan_id))
        if plan is None:
            raise WorkflowError("PLAN_NOT_FOUND", f"开采方案 {plan_id} 不存在", 404)

        fields = self._reserve_fields()
        if selection is None:
            if criteria is None:
                # 默认按原申请矿区编号取已确认储量材料。
                selection = ResourceFilter(
                    field_filters={"矿区编号": str(plan.get("矿区编号", ""))} if plan.get("矿区编号") else {},
                    status="已确认",
                )
            else:
                selection = build_selection(criteria, fields)

        matched = apply_resource_filters(store.rows("reserve"), selection, list_fields=fields)

        chosen_row: dict[str, Any] | None = None
        guarded = None
        if receipt_no:
            guarded = self.require_usable_material(receipt_no)
            rec_case = guarded["case"]
            chosen_row = next(
                (r for r in store.rows("reserve") if r.get("id") == rec_case.get("entry_id")),
                None,
            )
            if chosen_row is None:
                chosen_row = guarded.get("evidence")
        else:
            mine_code = str(plan.get("矿区编号") or "")
            exact = [r for r in matched if str(r.get("矿区编号", "")) == mine_code]
            preferred = [r for r in exact if r.get("status") == "已确认"] or exact
            if preferred:
                chosen_row = sorted(preferred, key=lambda r: int(r.get("id", 0)))[-1]
            elif matched:
                chosen_row = sorted(matched, key=lambda r: int(r.get("id", 0)))[-1]

        if chosen_row is None:
            raise WorkflowError(
                "NO_MATCHING_RESERVE",
                "按当前筛选契约没有可用于开采方案选材的储量台账记录",
                409,
                extra={"selection": selection.criteria(), "plan_id": plan_id},
            )

        from app.regulatory_csv import csv_header

        used_evidence = json.loads(self._dump(chosen_row))
        usage_no = self._new_no("EY")
        usage = {
            "usage_no": usage_no,
            "plan_id": int(plan_id),
            "plan_no": plan.get("方案编号"),
            "plan_mining_method": plan.get("开采方式"),
            "mine_code": plan.get("矿区编号"),
            "confirmed_by": confirmed_by or "开采方案确认人",
            "confirmed_at": now_text(),
            "contract": selection.contract_id,
            "criteria": selection.criteria(),
            "matched_count": len(matched),
            "matched_ids": [r.get("id") for r in matched],
            "used_entry_id": chosen_row.get("id"),
            "used_evidence": used_evidence,
            "receipt_no": receipt_no or (guarded["receipt_no"] if guarded else None),
            "csv_header": csv_header(fields),
            "csv_row": [chosen_row.get("id"), *(chosen_row.get(f, "") for f in fields), chosen_row.get("status", "")],
        }
        with self.database() as conn:
            self._save_usage(conn, usage)
            self._record_event(conn, "开采方案确认选材并留存证据", usage_no, {
                "plan_id": plan_id, "used_entry_id": chosen_row.get("id"),
                "matched_count": len(matched), "confirmed_by": usage["confirmed_by"],
                "receipt_no": usage["receipt_no"],
            })
        return {
            "ok": True,
            "message": (
                f"开采方案 {plan.get('方案编号') or plan_id} 已按筛选契约确认选材，"
                f"实际使用储量记录 id={chosen_row.get('id')} 的证据已留存（{usage_no}）"
            ),
            "usage": usage,
            "selection": selection.meta(),
            "matched_total": len(matched),
        }


# 进程级单例：路由与领域动作共用同一工作流仓储。
material_workflow = MaterialWorkflow()
