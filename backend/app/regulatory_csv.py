"""监管 CSV 渲染：列顺序、中文 BOM 与防公式字符处理保持既有业务契约。

列定义不变：``id`` + 模块 ``LIST_FIELDS``（既有业务列顺序）+ ``status``。
值以 ``=`` / ``+`` / ``-`` / ``@`` 开头时，按既有做法在前面加半角单引号，
避免电子表格把单元格当成公式。
"""
from __future__ import annotations

import csv
import io
from typing import Any, Sequence

from fastapi.responses import StreamingResponse

from app.filters import ResourceFilter


CSV_HEADER_FIRST = "id"
CSV_HEADER_LAST = "status"
FORMULA_PREFIX_CHARS = ("=", "+", "-", "@")


def escape_csv_value(value: Any) -> Any:
    """保留原值；对可能被表格解释为公式的文本加前导单引号。"""
    text = str(value)
    if text.startswith(FORMULA_PREFIX_CHARS):
        return "'" + text
    return value


def csv_header(list_fields: Sequence[str]) -> list[str]:
    return [CSV_HEADER_FIRST, *list_fields, CSV_HEADER_LAST]


def build_regulatory_csv(list_fields: Sequence[str], items: Sequence[dict[str, Any]]) -> str:
    """按既有业务列顺序生成监管 CSV 文本（含 UTF-8 BOM 与 LF 行终止）。"""
    output = io.StringIO()
    output.write("\ufeff")  # UTF-8 BOM，保证 Excel 正确识别中文
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(csv_header(list_fields))
    for item in items:
        values = [
            item.get("id"),
            *(item.get(field, "") for field in list_fields),
            item.get("status", ""),
        ]
        writer.writerow([escape_csv_value(value) for value in values])
    return output.getvalue()


def regulatory_csv_response(
    module: str,
    list_fields: Sequence[str],
    items: Sequence[dict[str, Any]],
    *,
    selection: ResourceFilter | None = None,
    matched_total: int | None = None,
    filename: str | None = None,
) -> StreamingResponse:
    """构造监管 CSV 流式响应，并带上筛选契约核对头。"""
    content = build_regulatory_csv(list_fields, items)
    headers = {
        "Content-Disposition": (
            f'attachment; filename="{filename or f"{module}.csv"}"'
        ),
    }
    if selection is not None:
        headers.update(selection.headers(matched_total=matched_total))
    return StreamingResponse(
        iter([content]),
        media_type="text/csv; charset=utf-8",
        headers=headers,
    )
