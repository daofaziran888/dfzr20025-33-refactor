"""资料筛选的共用读取契约。

列表入口 ``GET /api/{module}`` 与监管导出入口 ``GET /api/{module}/export``
过去各自从 ``request.query_params`` 抄了一遍相同的筛选读取逻辑。这里把
“从查询参数读取筛选 → 归一化 → 按既有语义匹配台账行”收拢为唯一契约，
两个入口与领域服务都走同一套写法，旧客户端的调用方式（参数名、取值、
分页、CSV 列）保持不变。

既有参数语义（不得在收拢时改变）：

* ``LIST_FIELDS`` 中的业务字段（如 ``矿种``、``矿区编号``、``所在地区``）：
  参数值 ``strip`` 后非空才生效，按 ``casefold`` 子串匹配
  （``期望 in 行值``），因此矿种仍用子串匹配，矿种别称/简称也能命中；
* 顶层 ``status`` 参数：对记录的英文键 ``status``（中文状态值）做**精确**
  相等匹配，例如 ``status=已确认`` 只命中已确认记录，不会子串命中“待确认”；
* ``keyword``：只在 ``LIST_FIELDS[0]`` 上做 casefold 子串匹配；
* 未知字段（如 ``区域编码``、``权限``、``role`` 等未登记进 ``LIST_FIELDS``
  的参数）照旧忽略，绝不能被当成业务筛选字段，也不能把英文 ``status``
  误当成某个中文业务字段。

响应头与响应体里的契约标识用于多实例交替读取时核对“实际采纳的是哪一组
旧规则”：无论请求落到哪个实例，只要返回
``X-Filter-Contract: resource-filter-read-contract/<version>``，
就说明两个入口采纳的是同一份收拢后的旧规则画像。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

#: 收拢后的共用读取契约标识。
FILTER_CONTRACT = "resource-filter-read-contract"
#: 契约版本；匹配语义发生变化时才递增。
FILTER_CONTRACT_VERSION = "1.0.0"
#: 保留的旧规则画像：两个入口原先各自实现的同一套语义。
RULE_PROFILE = "legacy-field-substring+status-exact+unknown-ignore"

#: 响应头名称（列表与导出都带）。
CONTRACT_HEADER = "X-Filter-Contract"
RULE_PROFILE_HEADER = "X-Filter-Rule-Profile"
MATCHED_TOTAL_HEADER = "X-Matched-Total"


@dataclass(frozen=True)
class ResourceFilter:
    """一次资料筛选的归一化结果（两个入口共用的读取契约产物）。"""

    #: 已归一化的业务字段筛选：字段名 -> strip 后的期望值。
    field_filters: dict[str, str] = field(default_factory=dict)
    #: 关键词（保持端点绑定的原值，不额外 strip，沿用旧行为）。
    keyword: str | None = None
    #: 审批状态精确值（保持端点绑定的原值）。
    status: str | None = None
    contract: str = FILTER_CONTRACT
    version: str = FILTER_CONTRACT_VERSION
    rule_profile: str = RULE_PROFILE

    @property
    def contract_id(self) -> str:
        return f"{self.contract}/{self.version}"

    def headers(self, *, matched_total: int | None = None) -> dict[str, str]:
        """需要写到 HTTP 响应上的契约核对头。"""
        headers = {
            CONTRACT_HEADER: self.contract_id,
            RULE_PROFILE_HEADER: self.rule_profile,
        }
        if matched_total is not None:
            headers[MATCHED_TOTAL_HEADER] = str(matched_total)
        return headers

    def criteria(self) -> dict[str, Any]:
        """可持久化/回显的筛选条件（不含契约元数据）。"""
        return {
            "field_filters": dict(self.field_filters),
            "keyword": self.keyword,
            "status": self.status,
        }

    def meta(self) -> dict[str, Any]:
        return {
            "filter_contract": self.contract_id,
            "filter_rule_profile": self.rule_profile,
            "applied_filters": self.criteria(),
        }


def read_resource_filter(
    params: Mapping[str, Any] | Sequence[tuple[str, Any]],
    list_fields: Sequence[str],
    *,
    keyword: str | None = None,
    status: str | None = None,
) -> ResourceFilter:
    """从查询参数读取并归一化筛选条件。

    这是列表与导出两个入口唯一的筛选读取写法。``params`` 可以是
    ``Request.query_params``（``QueryParams`` 的 ``items()`` 与旧代码一致，
    重复键取最后一个），也可以是普通映射或 ``(key, value)`` 序列。

    ``keyword`` / ``status`` 由端点显式声明并绑定（保留 OpenAPI 契约与
    旧客户端调用方式）；它们同时出现在原始查询串里也不会被误当作
    ``LIST_FIELDS`` 业务字段。
    """
    if hasattr(params, "items"):
        raw_items = list(params.items())  # type: ignore[union-attr]
    else:
        raw_items = list(params)

    allowed = set(list_fields)
    field_filters: dict[str, str] = {}
    for key, value in raw_items:
        if key not in allowed:
            # 未知字段（区域编码、权限、role、英文 status 等）照旧忽略。
            continue
        text = value.strip() if isinstance(value, str) else str(value).strip()
        if text:
            field_filters[key] = text

    return ResourceFilter(
        field_filters=field_filters,
        keyword=keyword,
        status=status,
    )


def _casefold_contains(expected: str, actual: Any) -> bool:
    """旧规则：期望值 casefold 后作为子串出现在行值 casefold 结果中。"""
    return expected.casefold() in str(actual if actual is not None else "").casefold()


def apply_resource_filters(
    rows: list[dict[str, Any]],
    filters: ResourceFilter | Mapping[str, str] | None = None,
    *,
    keyword: str | None = None,
    status: str | None = None,
    list_fields: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """按既有语义在台账行上应用筛选，返回新列表（不改原行/原列表）。

    接受 ``ResourceFilter`` 或裸 ``filters`` 映射；裸映射时需显式给出
    ``list_fields`` 以恢复“仅 LIST_FIELDS 生效”的旧校验。
    """
    if isinstance(filters, ResourceFilter):
        field_filters = dict(filters.field_filters)
        keyword = filters.keyword if keyword is None else keyword
        status = filters.status if status is None else status
        allowed = set(list_fields or [])
    else:
        field_filters = dict(filters or {})
        allowed = set(list_fields)

    result = list(rows)

    # 业务字段：子串匹配（含矿种别称等宽松命中），未知字段忽略。
    for field, expected in field_filters.items():
        if list_fields and field not in allowed:
            continue
        result = [row for row in result if _casefold_contains(expected, row.get(field))]

    # keyword 只搜第一个业务字段（旧行为）。
    if keyword and list_fields:
        first_field = list_fields[0]
        result = [row for row in result if _casefold_contains(keyword, row.get(first_field))]

    # 审批状态：对顶层 status 精确匹配（“已确认”不会命中“待确认”）。
    if status:
        result = [row for row in result if row.get("status") == status]

    return result


def paginate_rows(
    rows: list[dict[str, Any]], page: int = 1, size: int | None = 20
) -> list[dict[str, Any]]:
    """分页；``size=None`` 表示监管取件一次取全部符合条件的记录。"""
    if size is None:
        return list(rows)
    start = (page - 1) * size
    return rows[start:start + size]


def count_by_field(rows: list[dict[str, Any]], field: str) -> dict[str, int]:
    """按单个普通业务字段聚合计数（统计矿种时只认 ``矿种`` 这一个字段）。

    ``区域编码``、``权限``、英文 ``status`` 等都只是记录上的其他键，
    不会被当成另一个统计字段。
    """
    counts: dict[str, int] = {}
    for row in rows:
        value = row.get(field)
        key = str(value).strip() if value is not None and str(value).strip() else "未知"
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def contract_descriptor() -> dict[str, Any]:
    """供 ``GET /api/filter-contract`` 核对当前实例采纳的规则画像。"""
    return {
        "contract": FILTER_CONTRACT,
        "version": FILTER_CONTRACT_VERSION,
        "contract_id": f"{FILTER_CONTRACT}/{FILTER_CONTRACT_VERSION}",
        "rule_profile": RULE_PROFILE,
        "entries": [
            "GET /api/{module}（列表，默认分页 size=20）",
            "GET /api/{module}/export（监管 CSV，全量匹配）",
        ],
        "semantics": {
            "business_fields": "查询参数键属于模块 LIST_FIELDS 时生效：strip 非空，casefold 子串匹配",
            "mineral": "矿种按子串匹配，矿种别称/简称按同一子串语义命中",
            "mine_code": "矿区编号按既有业务字段子串语义匹配",
            "administrative_region": "行政区（如 zone.所在地区）按既有业务字段子串语义匹配",
            "status": "status 参数对记录顶层 status 精确匹配",
            "keyword": "keyword 仅匹配 LIST_FIELDS[0]",
            "unknown_fields": "未登记字段（区域编码、权限、role 等）一律忽略",
            "export_scope": "导出/监管取件返回全部符合条件记录，不受列表默认 20 条上限影响",
            "csv": "列顺序固定为 id + LIST_FIELDS + status；UTF-8 BOM；= + - @ 开头值加前导单引号",
        },
    }


# 兼容别名：收拢过程中不同调用习惯可能使用这些名字，统一指向同一读取契约。
read_filters = read_resource_filter
parse_query_filters = read_resource_filter
extract_filters = read_resource_filter
build_filter_selection = read_resource_filter
