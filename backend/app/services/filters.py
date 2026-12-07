"""筛选读取契约的服务层兼容入口。

真正的实现统一在 :mod:`app.filters`（列表路由、导出路由与
``BaseModuleService.list_entries`` 共用）。这里保留
``app.services.filters`` 导入路径，便于既有/外部测试按服务层习惯引用。
"""
from __future__ import annotations

from app.filters import (  # noqa: F401
    CONTRACT_HEADER,
    FILTER_CONTRACT,
    FILTER_CONTRACT_VERSION,
    MATCHED_TOTAL_HEADER,
    RULE_PROFILE_HEADER,
    RULE_PROFILE,
    ResourceFilter,
    apply_resource_filters,
    contract_descriptor,
    count_by_field,
    extract_filters,
    paginate_rows,
    parse_query_filters,
    read_filters,
    read_resource_filter,
)

__all__ = [
    "FILTER_CONTRACT",
    "FILTER_CONTRACT_VERSION",
    "RULE_PROFILE",
    "CONTRACT_HEADER",
    "RULE_PROFILE_HEADER",
    "MATCHED_TOTAL_HEADER",
    "ResourceFilter",
    "read_resource_filter",
    "read_filters",
    "parse_query_filters",
    "extract_filters",
    "apply_resource_filters",
    "paginate_rows",
    "count_by_field",
    "contract_descriptor",
]
