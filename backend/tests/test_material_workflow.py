"""资料收件—撤发—核验—重取—回查—选材留证的领域服务测试。

完整复刻任务叙述中的钼矿案例：待确认钼矿与已确认同名矿区并存；备案员按
钼矿+已确认筛选并签收；另一经办更正并撤发；审批员凭原收件号核验；旧件
拒绝、新件可用；按原号重试恢复具体待办；监管回查范围与责任；方案确认
留存实际使用的储量证据。

测试使用独立的工作流 SQLite 与专用台账/方案夹具（结束即清理），不依赖
HTTP 客户端。
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="material-test-")
_DEFAULT_MATERIAL_DB = os.environ.get("MATERIAL_DB")

from app.store import store  # noqa: E402
from app.services.material_case import (  # noqa: E402
    WorkflowError,
    material_workflow,
)
from app.services.plan import PlanService  # noqa: E402


RESERVE_CONFIRMED_ID = 9102
RESERVE_PENDING_ID = 9106
PLAN_ID = 9202
PLAN_ACTION_ID = 9203


def _reserve_rows():
    return [
        {
            "id": RESERVE_CONFIRMED_ID, "status": "已确认", "pending": False, "abnormal": False,
            "矿区编号": "ZONE-TM-002", "矿种": "钼矿", "探明储量": "85万吨",
            "可采储量": "52万吨", "评估日期": "2025-10-15", "评估机构": "河南省地质勘查院",
            "有效期": "2025-10-15至2028-10-14",
        },
        {
            "id": RESERVE_PENDING_ID, "status": "待确认", "pending": True, "abnormal": False,
            "矿区编号": "ZONE-TM-006", "矿种": "钼矿", "探明储量": "46万吨",
            "可采储量": "28万吨", "评估日期": "2026-11-20", "评估机构": "河南省地质勘查院",
            "有效期": "2026-11-20至2031-11-19",
            "区域编码": "410324", "权限": "县级只读",
        },
    ]


def _plan_rows():
    return [
        {
            "id": PLAN_ID, "status": "待确认", "pending": True, "abnormal": False,
            "矿区编号": "ZONE-TM-002", "方案编号": "PLAN-TM-202602",
            "开采方式": "露天开采", "设计产能": "8000吨/日", "设计年限": "15年",
            "编制单位": "洛阳有色矿业设计院", "审核状态": "待审",
        },
        {
            "id": PLAN_ACTION_ID, "status": "待确认", "pending": True, "abnormal": False,
            "矿区编号": "ZONE-TM-002", "方案编号": "PLAN-TM-202603",
            "开采方式": "地下开采", "设计产能": "6000吨/日", "设计年限": "18年",
            "编制单位": "江铜集团设计院", "审核状态": "待审",
        },
    ]


class MaterialWorkflowScenarioTests(unittest.TestCase):
    def setUp(self):
        # 每个用例使用独立工作流库，结束后恢复进程原环境，避免影响同进程其他测试。
        self._material_db = str(Path(_TMP) / f"material-{self._testMethodName}.sqlite3")
        os.environ["MATERIAL_DB"] = self._material_db
        material_workflow.reset()
        with store.edit("reserve"):
            rows = store.rows("reserve")
            rows.extend(r for r in _reserve_rows() if not any(x.get("id") == r["id"] for x in rows))
        with store.edit("plan"):
            rows = store.rows("plan")
            rows.extend(r for r in _plan_rows() if not any(x.get("id") == r["id"] for x in rows))

    def tearDown(self):
        material_workflow.reset()
        with store.edit("reserve"):
            rows = store.rows("reserve")
            rows[:] = [r for r in rows if int(r.get("id", 0)) < 9100]
        with store.edit("plan"):
            rows = store.rows("plan")
            rows[:] = [r for r in rows if int(r.get("id", 0)) < 9200]
        if _DEFAULT_MATERIAL_DB is None:
            os.environ.pop("MATERIAL_DB", None)
        else:
            os.environ["MATERIAL_DB"] = _DEFAULT_MATERIAL_DB

    def test_full_molybdenum_revocation_scenario(self):
        wf = material_workflow

        # 1) 登记并签收已确认同名矿区材料（id=9102，钼矿/已确认/85万吨）
        received = wf.receive_receipt({
            "receipt_no": "SJ-T-0001", "entry_id": RESERVE_CONFIRMED_ID,
            "clerk": "备案员林岚", "plan_id": PLAN_ID,
        })
        self.assertTrue(received["ok"])
        signed = wf.sign_receipt(
            "SJ-T-0001", signed_by="备案员林岚", plan_id=PLAN_ID,
            purpose="供开采方案使用", approver="审批员王核验", follower="跟进人郑复查",
        )
        case = signed["receipt"]
        self.assertEqual(case["stage"], "已签收")
        self.assertEqual(case["permit_decision"], "未签发")
        self.assertEqual(case["evidence"]["探明储量"], "85万吨")
        self.assertTrue(any(t["kind"] == "核验储量资料" for t in case["todos"]))

        # 2) 撤发前方案按“钼矿+已确认”匹配集合选材并留存实际证据
        confirmed = wf.confirm_plan_materials(
            PLAN_ID,
            criteria={"query": {"矿种": "钼矿", "status": "已确认"}},
            receipt_no="SJ-T-0001", confirmed_by="方案审批员",
        )
        self.assertTrue(confirmed["ok"], confirmed)
        # 钼矿+已确认 契约集合包含种子同名矿区 id=2 与本用例夹具 9102；
        # 凭签收收件号选材时，实际使用的是该收件固化的 9102 证据。
        self.assertEqual(set(confirmed["usage"]["matched_ids"]), {2, RESERVE_CONFIRMED_ID})
        self.assertEqual(confirmed["matched_total"], 2)
        usage = confirmed["usage"]
        self.assertEqual(usage["used_entry_id"], RESERVE_CONFIRMED_ID)
        self.assertEqual(usage["used_evidence"]["探明储量"], "85万吨")
        self.assertEqual(len(wf.list_usages(PLAN_ID)), 1)

        # 3) 另一经办更正一笔并发出撤发通知（范围用同一筛选契约解析）
        revoked = wf.revoke_receipt(
            "SJ-T-0001",
            operator="经办陈更正",
            reason="储量更正并撤发签收资料",
            correction={"field": "探明储量", "before": "85万吨", "after": "92万吨"},
            issued_by="监管端周回查",
            revoke_no="CF-T-0001",
            follower="跟进人郑复查",
            scope_filters={"field_filters": {"矿种": "钼矿"}, "status": "已确认"},
        )
        notice = revoked["notice"]
        self.assertEqual(notice["revoke_no"], "CF-T-0001")

        # 台账更正落库且留痕；签收证据快照保持受理时事实
        row = store.find("reserve", RESERVE_CONFIRMED_ID)
        self.assertEqual(row["探明储量"], "92万吨")
        self.assertEqual(row["corrections"][0]["before"], "85万吨")
        case = wf.get_receipt("SJ-T-0001")
        self.assertTrue(case["old_material_blocked"])
        self.assertEqual(case["evidence"]["探明储量"], "85万吨")

        # 范围：原收件 + 筛选命中台账 + 已用于方案的证据
        kinds = {(s["kind"], s.get("ref")) for s in notice["scope"]}
        self.assertIn(("receipt", "SJ-T-0001"), kinds)
        self.assertTrue(any(s["kind"] == "ledger_record" and s.get("entry_id") == RESERVE_CONFIRMED_ID
                            for s in notice["scope"]))
        self.assertTrue(any(s["kind"] == "evidence_usage" for s in notice["scope"]))

        # 责任链：实际办理角色与姓名齐全
        responsibility = {r["role"]: r["name"] for r in notice["responsibility"]}
        self.assertEqual(responsibility["签收人"], "备案员林岚")
        self.assertEqual(responsibility["撤发经办人"], "经办陈更正")
        self.assertEqual(responsibility["监管签发方"], "监管端周回查")
        self.assertEqual(responsibility["审批员"], "审批员王核验")
        self.assertEqual(responsibility["跟进人"], "跟进人郑复查")

        # 已留存证据不被撤发改写；更早的种子已获准记录保持原事实
        self.assertEqual(wf.list_usages(PLAN_ID)[0]["used_evidence"]["探明储量"], "85万吨")
        self.assertEqual(store.find("reserve", 1)["status"], "已确认")

        # 4) 审批员只提交原收件号继续核验：证据仍可复核，但旧文件不可用
        view = wf.verify_receipt("SJ-T-0001", approver="审批员王核验")
        self.assertTrue(view["evidence_reviewable"])
        self.assertEqual(view["accepted_evidence"]["探明储量"], "85万吨")
        self.assertTrue(view["revoked"])
        self.assertFalse(view["old_file_usable"])

        # 5) 明确拒绝用旧文件
        with self.assertRaises(WorkflowError) as cm:
            wf.require_usable_material("SJ-T-0001")
        self.assertEqual(cm.exception.code, "OLD_RECEIPT_REVOKED")
        self.assertEqual(cm.exception.status_code, 409)
        self.assertIn("CF-T-0001", cm.exception.message)
        with self.assertRaises(WorkflowError):
            wf.confirm_plan_materials(PLAN_ID, receipt_no="SJ-T-0001")

        # 6) 撤发后新收件（指向待确认钼矿 id=9106）：旧号关联新号，新号可用
        reintake = wf.reintake(
            "SJ-T-0001", new_receipt_no="SJ-T-0002", entry_id=RESERVE_PENDING_ID,
            operator="备案员林岚", follower="跟进人郑复查",
        )
        self.assertEqual(reintake["new_receipt"]["entry_id"], RESERVE_PENDING_ID)
        self.assertEqual(wf.get_receipt("SJ-T-0001")["new_receipt_no"], "SJ-T-0002")
        usable = wf.require_usable_material("SJ-T-0002")
        self.assertEqual(usable["evidence"]["矿区编号"], "ZONE-TM-006")

        # 新收件支撑新申请选材留证
        new_usage = wf.confirm_plan_materials(
            PLAN_ID,
            criteria={"field_filters": {"矿区编号": "ZONE-TM-006"}, "status": "待确认"},
            receipt_no="SJ-T-0002",
        )
        self.assertEqual(new_usage["usage"]["used_entry_id"], RESERVE_PENDING_ID)

        # 7) 跟进人按原号重试：恢复具体待办，重复重试累计且不换 todo_no
        first = wf.retry_receipt("SJ-T-0001", follower="跟进人郑复查")
        todo1 = first["todo"]
        self.assertEqual(todo1["kind"], "重新取件")
        self.assertEqual(todo1["status"], "已恢复")
        self.assertEqual(todo1["new_receipt_no"], "SJ-T-0002")
        self.assertEqual(todo1["retries"], 1)
        second = wf.retry_receipt("SJ-T-0001", follower="跟进人郑复查")
        self.assertEqual(second["todo"]["todo_no"], todo1["todo_no"])
        self.assertEqual(second["todo"]["retries"], 2)

        # 8) 监管回查范围与责任、时间线
        trace = wf.trace_revocation(revoke_no="CF-T-0001")
        self.assertEqual(trace["scope_count"], len(trace["scope"]))
        self.assertGreaterEqual(trace["scope_count"], 3)
        self.assertTrue(any(e["kind"] == "按原号重试恢复待办" for e in trace["timeline"]))
        trace_by_receipt = wf.trace_revocation(receipt_no="SJ-T-0001")
        self.assertEqual(trace_by_receipt["notice"]["revoke_no"], "CF-T-0001")

    def test_sign_without_revocation_keeps_verify_todo_recoverable(self):
        wf = material_workflow
        wf.receive_receipt({"receipt_no": "SJ-T-A", "entry_id": RESERVE_CONFIRMED_ID})
        wf.sign_receipt("SJ-T-A", signed_by="备案员")
        recovered = wf.retry_receipt("SJ-T-A", follower="跟进人")
        self.assertEqual(recovered["todo"]["kind"], "核验储量资料")
        self.assertEqual(recovered["todo"]["retries"], 1)

    def test_unknown_and_invalid_paths_raise(self):
        with self.assertRaises(WorkflowError) as cm:
            material_workflow.require_receipt("MISSING")
        self.assertEqual(cm.exception.status_code, 404)
        with self.assertRaises(WorkflowError):
            material_workflow.trace_revocation(revoke_no="NOPE")
        material_workflow.receive_receipt({"receipt_no": "SJ-T-B", "entry_id": RESERVE_CONFIRMED_ID})
        with self.assertRaises(WorkflowError) as cm:
            material_workflow.reintake("SJ-T-B")  # 未撤发不能重取
        self.assertEqual(cm.exception.code, "REINTAKE_WITHOUT_REVOCATION")
        with self.assertRaises(WorkflowError):
            material_workflow.confirm_plan_materials(9999)  # 方案不存在

    def test_duplicate_receipt_same_record_is_replay(self):
        wf = material_workflow
        first = wf.receive_receipt({"receipt_no": "SJ-T-DUP", "entry_id": RESERVE_CONFIRMED_ID})
        second = wf.receive_receipt({"receipt_no": "SJ-T-DUP", "entry_id": RESERVE_CONFIRMED_ID})
        self.assertTrue(first["ok"])
        self.assertTrue(second["replayed"])

    def test_generic_plan_action_persists_evidence(self):
        entry, message = PlanService().run_action(PLAN_ACTION_ID, "确认选材")
        self.assertIsNotNone(entry)
        self.assertIn("证据已留存", message)
        usages = material_workflow.list_usages(PLAN_ACTION_ID)
        self.assertTrue(any(u["used_entry_id"] == RESERVE_CONFIRMED_ID for u in usages))


if __name__ == "__main__":
    unittest.main()
