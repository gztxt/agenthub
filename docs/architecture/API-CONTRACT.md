# API 契约（T7-02，additive / 增量）

> 契约门面：`GET /api/contract`（只读）返回同一份文档；实现 `src/api_contract.py`。
> **强制范围**：只对新增端点生效（`additive`）。存量端点保持 FastAPI 默认 `{"detail": ...}`
> 与各模块既有回包形状，不改全局异常处理器、不给存量路由套分页（避免破坏既有前端与测试断言）。

## 1. 版本与自动文档

| 项 | 值 |
|---|---|
| 契约版本 | `contract: 1`（`api_contract.CONTRACT_VERSION`） |
| 协议版本 | `protocol: 1`（与 `/api/meta` 的 `PROTOCOL_VERSION` 同源） |
| 服务端版本 | `version: request.app.version`（与 `/health.version` 同源） |
| OpenAPI | `GET /openapi.json`（FastAPI 自动生成） |
| Swagger UI | `GET /docs` |
| ReDoc | `GET /redoc` |
| 能力协商 | `GET /api/meta`（protocol / capabilities / min_client） |
| 契约文档 | `GET /api/contract` |

## 2. 错误格式（新端点）

```json
{"ok": false, "error": "bad_request", "message": "人能读懂的一句话", "detail": null}
```

- 构造：`api_contract.error_body(code, message, detail=None)` / `api_contract.error_response(status_code, code, message, detail)`。
- 状态码 ↔ code 约定：`bad_request=400`、`unauthorized=401`、`forbidden=403`、`not_found=404`、
  `conflict=409`、`unprocessable=422`、`rate_limited=429`、`unavailable=503`、`internal=500`（`ERROR_CODES`）。
- 422 请求校验：存量仍是 FastAPI 默认 `{"detail": [...]}`（唯 `/api/intake*` 另附 `ok/error` 人话）。

## 3. 分页（新端点）

- 查询参数：`limit`（默认 `50`，上限 `500`）+ `offset`（`>=0`，默认 `0`）。
- 回包：`{items, total, count, limit, offset, has_more}`。
- 纯函数：
  - `page_window(limit, offset, max_limit=500) -> (limit, offset)`：非法值回落默认，越界夹逼；
  - `paginate(items, limit=50, offset=0, max_limit=500)`：切片并给出 `has_more`。

## 4. 鉴权返回与凭据方式

| 场景 | 凭据 | 说明 |
|---|---|---|
| 人（浏览器） | 会话 Cookie | 登录后下发 `HttpOnly` + `SameSite=Lax`（https 时 `Secure`） |
| 机器 | `Authorization: Basic ...` | 用户/凭据校验 |
| 高危写操作 | `x-hub-approval: <aid>:<ticket>` | 一次性审批票，参数绑定 + TTL，`verify_and_consume` 校验 |
| 读 | 回环匿名 legacy 放行；非回环匿名 401 | `read_gate` 中间件 |
| 写 | `writeauth.write_gate` + `authz` scope | 写路由必须声明 `authz.WRITE_ROUTE_SCOPES`（细粒度 `WRITE_ROUTE_FINE_SCOPES`），读路由声明 `authz.READ_ROUTE_SCOPES` |

> 共享 token（`x-hub-token` / `x-term-token` / `?token=`）已整体删除，不再有兼容分支。

## 5. 关联与可观测

- 链路关联：`unified_events.trace_id`；`GET /api/events/timeline?trace_id=<id>`（T6-02）。
- 成本 / 质量 / 告警：`GET /api/costs/summary`、`GET /api/quality/metrics`、`GET /api/alerts`（T6-03~05）。

## 6. 新增端点检查清单

1. 写路由：在 `src/authz.py` 粗表 + 细表各加一行，必要时进 `SIDE_EFFECT_ROUTES`；同步计数测试；
2. 读路由：在 `READ_ROUTE_SCOPES` 加一行；新增端点必须同步 `tests/test_term_embed_split_l0.py` 端点数；
3. 错误体用 `error_body` / `error_response`；列表端点用 `paginate`；
4. 在 `tests/README.md` 计数历史行追加实测值并跑全量 `bash scripts/run_tests.sh hermetic`。
