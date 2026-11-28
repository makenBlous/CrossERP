# P4-03a — 平台连接器、平台授权、导入向导、同步沙盒与外部账套（13 接口）

- **所属功能包：** [P4-03-connectors-ledger-targets](P4-03-connectors-ledger-targets.md) | [Stage 8 总览](PLAN.md)
- **状态：** 已完成（已合入并完成隔离 SQLite 包级关账；MySQL 8.4 按 D4 路径 B 挂账）
- **写集：** `src/crosserp/integrations/`、`src/crosserp/api/routers/integrations.py`、`tests/api/test_p4_integrations.py`

## 接口清单（13 个）

`GET /integrations/connectors`、`GET /integrations/platform-auths`、`POST /integrations/platform-auths/{platform}/connect`、`DELETE /integrations/platform-auths/{platform}`、`POST /integrations/imports`、`POST /integrations/imports/{id}/preview`、`POST /integrations/imports/{id}/confirm`、`GET /integrations/sync-jobs`、`POST /integrations/sync-jobs`、`GET /integrations/ledger-targets/{target}`、`PUT /integrations/ledger-targets/{target}`、`POST /integrations/ledger-targets/{target}/test`、`GET /integrations/logs`。

## 逐条验收标准

1. 连接器按文件导入 → `amazon_sp_api` → `shopify` → `lingxing` 顺序提供能力清单与表单 schema；外部账套按 `kingdee` → `yonyou` → `erpnext` 提供。
2. 平台凭据与账套连接秘钥通过 `AES-256-GCM` 加密保存，拒收掩码回写，任何读/日志/审计接口均零回显。
3. `POST /integrations/imports` 与 `confirm` 走 `ActionDispatcher` 支持 24h 撤销并保留 `ImportBatch` 完整溯源。
4. `POST /integrations/sync-jobs` 与 `ledger-targets/{target}/test` 使用确定性沙盒契约桩，不发起真实外网请求，不绕过 `ledger/write_service.py` 审批门控。
