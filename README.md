# 流转 · 投递中心

接收投递请求，分配可过期的执行租约并核对完成回执。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 隔离处置工作台

隔离记录除按文字检索外，还提供**按处置资格筛选**与完整的凭证办理链路，路由前缀 `/api/quarantine`（OpenAPI 标签“隔离处置”）。种子数据包含到期案件 `I20`（岗位 A）、待另一岗确认的 `I21`，以及指向 `I20` 的投递提醒 `NOTI-I20`；首次启动自动写入 `backend/runtime/workbench.sqlite3`。

资格分档（`GET /api/quarantine/eligible?bucket=待处置|待另一岗确认|已到期`，不带 `bucket` 返回全部与各档计数）：

- **待处置**：当前当班承办岗可办理、且未进入确认环节；
- **待另一岗确认**：已提交处置，等待另一岗位确认；
- **已到期**：处置时限已过仍未结案（岗位可从到期清单直接开工）。

通用列表 `GET /api/quarantine?分档=已到期`（也接受 `bucket`/`处置资格`）复用同一套判定；`keyword` 现在跨全部字段检索。

核心约定：

- 凭证分 `查询凭证` 与 `处置凭证`，绑定 `案件 + 承办岗位 + 班次 + 处置时限快照`；换班或时限更正后旧凭证自动失效，且不能跨案件放行（跨案返回 409/403）。
- 筛选与新开申请只对当前当班岗位开放；`POST /api/quarantine/posts/switch` 切换岗位/班次。
- 同一案件最多一个活动申请；重复开启返回 409 并给出 `可继续申请编号`。移交后原申请标记“已移交”，接班人凭本岗凭证另开申请，两岗均可凭原申请号核对受理状态与后续责任。
- 提交同一凭证幂等返回原受理结果，可复现“接收回复没到”；`POST /api/quarantine/applications/{编号}/reply-control` 可暂停/恢复回复投递（暂停时提交返回 202、`回复送达=false`）。
- 每次 `GET /api/quarantine/cases/{id}` 打开记录都会保存当时显示的处置理由快照，`GET /api/quarantine/cases/{id}/open-log?post=A` 换班后仍可追回。
- 投递提醒通过 `POST /api/quarantine/notices/{notice_id}/open-application` 凭处置凭证开启申请；旧查询凭证提交时返回当前办理资格或可继续的请求。

I20 跨岗演练（A 从到期清单开工 → 暂停回复 → 延期更正 → 移交 B → B 用本岗资格申请 → 两岗查原号）已由 `backend/tests/test_quarantine_flow.py` 覆盖；`make test` 共 7 个用例。

```sh
# A 班查看到期清单并领取 I20 查询凭证
curl 'http://127.0.0.1:8000/api/quarantine/eligible?bucket=%E5%B7%B2%E5%88%B0%E6%9C%9F'
curl -X POST http://127.0.0.1:8000/api/quarantine/credentials \
  -H 'Content-Type: application/json' \
  -d '{"案件":"I20","类型":"查询凭证"}'
# A 开申请、暂停回复、提交（首次返回 202，回复未送达；重试幂等）
curl -X POST http://127.0.0.1:8000/api/quarantine/applications \
  -H 'Content-Type: application/json' \
  -d '{"凭证号":"Q0001","处置理由":"I20 拟隔离退回"}'
curl -X POST http://127.0.0.1:8000/api/quarantine/cases/4/deadline \
  -H 'Content-Type: application/json' \
  -d '{"处置时限":"2026-12-05T18:00:00+00:00","说明":"延期更正"}'
curl -X POST http://127.0.0.1:8000/api/quarantine/cases/4/handover \
  -H 'Content-Type: application/json' \
  -d '{"岗位":"B","班次":"2026-12-01-夜班"}'
curl -X POST http://127.0.0.1:8000/api/quarantine/posts/switch \
  -H 'Content-Type: application/json' \
  -d '{"岗位":"B","班次":"2026-12-01-夜班"}'
# B 凭自己的处置凭证申请并提交；随后两岗查询各自原申请号
curl -X POST http://127.0.0.1:8000/api/quarantine/credentials \
  -H 'Content-Type: application/json' \
  -d '{"案件":"I20","类型":"处置凭证"}'
```

