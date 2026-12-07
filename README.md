# 矿产资源开采审批调度服务

接收矿区登记、开采方案与安全核查请求，分配可过期的审批租约并核对回执。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 资料筛选共用契约与收件监管

列表 `GET /api/{module}` 与监管导出 `GET /api/{module}/export` 的筛选读取统一收拢到 `backend/app/filters.py` 的 `read_resource_filter` / `ResourceFilter`，匹配统一走 `apply_resource_filters`（`BaseModuleService.list_entries` 与两个入口共用）。既有语义不变：

- `矿种`、`矿区编号`、`所在地区` 等属于模块 `LIST_FIELDS` 的参数：`strip` 非空后按 `casefold` 子串匹配（矿种别称/简称同样命中）；
- `status` 参数对记录顶层 `status` 精确匹配（`status=已确认` 不会命中“待确认”）；`keyword` 只搜首个业务字段；
- 未登记字段（如 `区域编码`、`权限`、`role`）一律忽略；
- 列表仍默认分页（`size=20`，上限 200）；导出与监管取件 `GET /api/regulatory/records/{module}` 一次返回全部匹配记录；
- 监管 CSV 列顺序固定为 `id` + 模块 `LIST_FIELDS` + `status`，带 UTF-8 BOM，`= + - @` 开头的值加前导单引号。

每个列表/导出响应都带 `X-Filter-Contract`、`X-Filter-Rule-Profile` 头（列表 JSON 另含 `filter_contract`、`applied_filters`），`GET /api/filter-contract` 可核对当前实例实际采纳的规则画像；多实例交替读取时据此确认两边采纳的是同一份旧规则。

资料收件—签收—撤发—复核—重取—回查—选材留证工作流（状态保存在独立的 `backend/runtime/material_workflow.sqlite3`，可用 `MATERIAL_DB` 覆盖）：

- `POST /api/material/receipts`：按收件号登记台账资料（同号重放返回原记录）；
- `POST /api/material/receipts/{receipt_no}/sign`：备案员签收并固化受理证据快照；
- `POST /api/material/receipts/{receipt_no}/revoke`：另一经办更正字段并发出撤发通知，解析撤发范围与实际办理责任；
- `POST|GET /api/material/receipts/{receipt_no}/verify`：审批员只提交原收件号继续核验（已受理证据仍可复核）；
- `POST /api/material/receipts/{receipt_no}/use`：取用旧文件的统一守卫，撤发后的旧收件返回 409 `OLD_RECEIPT_REVOKED`；
- `POST /api/material/receipts/{receipt_no}/reintake`：撤发后生成新收件号，新号可正常使用；
- `POST /api/material/receipts/{receipt_no}/retry`：跟进人按原号重试，恢复该案件当前的具体待办（幂等累计）；
- `GET /api/regulatory/revocations/{revoke_no}`（或 `GET /api/material/receipts/{receipt_no}/revocation`）：回查撤发范围、责任链与事件时间线；
- `POST /api/plans/{plan_id}/material-confirmation`：用同一筛选契约选取匹配储量台账记录完成方案选材，把实际使用的储量行快照与筛选条件留存到 `GET /api/plans/{plan_id}/evidence`；通用动作 `POST /api/plan/{id}/actions {"action":"确认选材"}` 也会触发留证；
- `GET /api/statistics/mineral-counts?module=reserve`：只按 `矿种` 单个字段统计。
