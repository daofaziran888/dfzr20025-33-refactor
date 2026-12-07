"""共用筛选读取契约的单元测试：锁定收拢后的既有语义。

不依赖 httpx/TestClient，直接验证 ``app.filters`` 的读取、匹配、分页、
统计与 CSV 渲染，保证列表与导出两个入口共用同一份契约且行为不变。
"""
from __future__ import annotations

import unittest

from starlette.datastructures import QueryParams

from app.filters import (
    FILTER_CONTRACT,
    apply_resource_filters,
    contract_descriptor,
    count_by_field,
    paginate_rows,
    read_resource_filter,
)
from app.regulatory_csv import build_regulatory_csv
from app.services.reserve import ReserveService


RESERVE_FIELDS = ReserveService.LIST_FIELDS

ROWS = [
    {"id": 1, "status": "已确认", "矿区编号": "ZONE-SX-001", "矿种": "无烟煤", "探明储量": "3.2亿吨"},
    {"id": 2, "status": "已确认", "矿区编号": "ZONE-HN-002", "矿种": "钼矿", "探明储量": "85万吨"},
    {"id": 4, "status": "待确认", "矿区编号": "ZONE-JX-004", "矿种": "铜矿", "探明储量": "120万吨"},
    {"id": 6, "status": "待确认", "矿区编号": "ZONE-HN-006", "矿种": "钼矿", "探明储量": "46万吨",
     "区域编码": "410324", "权限": "县级只读"},
    {"id": 7, "status": "草稿", "矿区编号": "ZONE-HN-007", "矿种": "辉钼矿", "探明储量": "12万吨"},
]


class ReadContractTests(unittest.TestCase):
    def test_reads_registered_fields_strips_and_ignores_unknown(self):
        selection = read_resource_filter(
            QueryParams("矿种=%20钼矿%20&status=已确认&区域编码=410324&权限=admin&role=regulator"),
            RESERVE_FIELDS,
            status="已确认",
        )
        self.assertEqual(selection.field_filters, {"矿种": "钼矿"})
        self.assertEqual(selection.status, "已确认")
        self.assertNotIn("区域编码", selection.field_filters)
        self.assertNotIn("权限", selection.field_filters)
        self.assertTrue(selection.contract_id.startswith(f"{FILTER_CONTRACT}/"))
        self.assertIn("legacy-field-substring", selection.rule_profile)

    def test_empty_values_are_ignored(self):
        selection = read_resource_filter(
            QueryParams("矿种=&矿区编号=%20%20"), RESERVE_FIELDS
        )
        self.assertEqual(selection.field_filters, {})

    def test_duplicate_keys_use_last_value_like_old_items(self):
        selection = read_resource_filter(
            QueryParams("矿种=铜矿&矿种=钼矿"), RESERVE_FIELDS
        )
        self.assertEqual(selection.field_filters, {"矿种": "钼矿"})

    def test_plain_mapping_and_sequence_accepted(self):
        s1 = read_resource_filter({"矿种": "钼矿"}, RESERVE_FIELDS)
        self.assertEqual(s1.field_filters, {"矿种": "钼矿"})
        s2 = read_resource_filter([("矿种", "钼矿")], RESERVE_FIELDS)
        self.assertEqual(s2.field_filters, {"矿种": "钼矿"})


class MatchingSemanticsTests(unittest.TestCase):
    def test_mineral_uses_substring_and_alias_hits(self):
        selection = read_resource_filter(
            QueryParams("矿种=钼矿"), RESERVE_FIELDS
        )
        matched = apply_resource_filters(ROWS, selection, list_fields=RESERVE_FIELDS)
        self.assertEqual({r["id"] for r in matched}, {2, 6, 7})  # 钼矿 + 辉钼矿别称

    def test_status_is_exact_not_substring(self):
        matched = apply_resource_filters(
            ROWS, {"矿种": "钼矿"}, status="已确认", list_fields=RESERVE_FIELDS
        )
        self.assertEqual([r["id"] for r in matched], [2])  # 待确认的 id6 不得命中

        confirmed = apply_resource_filters(ROWS, status="已确认", list_fields=RESERVE_FIELDS)
        self.assertEqual({r["id"] for r in confirmed}, {1, 2})

    def test_unknown_bare_filter_field_ignored(self):
        matched = apply_resource_filters(
            ROWS, {"区域编码": "410324", "矿种": "钼矿"}, list_fields=RESERVE_FIELDS
        )
        self.assertEqual({r["id"] for r in matched}, {2, 6, 7})

    def test_keyword_targets_first_list_field(self):
        matched = apply_resource_filters(
            ROWS, keyword="HN", list_fields=RESERVE_FIELDS
        )
        self.assertEqual({r["id"] for r in matched}, {2, 6, 7})
        # keyword=钼 不会去搜矿种（旧行为：只搜 LIST_FIELDS[0]=矿区编号）
        self.assertEqual(apply_resource_filters(ROWS, keyword="钼", list_fields=RESERVE_FIELDS), [])

    def test_casefold_case_insensitive(self):
        rows = [{"id": 1, "status": "已确认", "矿区编号": "zone-hn-002", "矿种": "Mo"}]
        matched = apply_resource_filters(
            rows, {"矿区编号": "ZONE-HN"}, list_fields=["矿区编号"]
        )
        self.assertEqual(matched, rows)

    def test_pagination_none_returns_all(self):
        self.assertEqual(len(paginate_rows(ROWS, page=1, size=2)), 2)
        self.assertEqual(len(paginate_rows(ROWS, page=2, size=2)), 2)
        self.assertEqual(len(paginate_rows(ROWS, size=None)), len(ROWS))


class MineralCountTests(unittest.TestCase):
    def test_count_only_by_mineral_field(self):
        counts = count_by_field(ROWS, "矿种")
        self.assertEqual(counts["钼矿"], 2)
        self.assertEqual(counts["辉钼矿"], 1)
        self.assertNotIn("410324", counts)  # 区域编码只是普通字段
        self.assertNotIn("已确认", counts)  # 英文 status 的中文值不得成为另一字段

    def test_missing_mineral_buckets_to_unknown(self):
        self.assertEqual(count_by_field([{"矿种": ""}, {"矿种": None}], "矿种"), {"未知": 2})


class CsvContractTests(unittest.TestCase):
    def test_header_order_bom_and_formula_escaping(self):
        csv_text = build_regulatory_csv(
            ["矿区编号", "矿种", "探明储量"],
            [{
                "id": 9, "矿区编号": "ZONE-X-009", "矿种": "=钼矿",
                "探明储量": "+100", "status": "@已确认",
            }],
        )
        self.assertTrue(csv_text.startswith("﻿id,矿区编号,矿种,探明储量,status\n"))
        lines = csv_text.splitlines()
        self.assertEqual(lines[0], "﻿id,矿区编号,矿种,探明储量,status")
        self.assertIn("9,ZONE-X-009,'=钼矿,'+100,'@已确认", lines[1])
        self.assertIn("钼矿", csv_text)  # 中文保留

    def test_descriptor_documents_contract(self):
        desc = contract_descriptor()
        self.assertEqual(desc["contract"], FILTER_CONTRACT)
        self.assertIn("status", desc["semantics"])
        self.assertIn("unknown_fields", desc["semantics"])


if __name__ == "__main__":
    unittest.main()
