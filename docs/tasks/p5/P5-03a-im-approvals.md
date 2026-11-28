# P5-03a — 可插拔 IM 审批渠道、OAuth 绑定与防重放回调（8 接口）

- **所属功能包：** [P5-03-im-approval-regression](P5-03-im-approval-regression.md) | [Stage 10 总览](PLAN.md)
- **状态：** 已完成（`S10-4` 交付 8 接口并对齐 `_dispatcher` `ai_mode` 联动，独立验收通过）
- **写集：** `src/crosserp/channels/`、`src/crosserp/api/routers/im.py`、`tests/api/test_p5_im_approvals.py`

## 接口清单（8 个）

`GET /im/bindings/me`、`POST /im/bindings/{channel}/start`、`GET /im/bindings/{channel}/oauth-callback`、`DELETE /im/bindings/{channel}`、`GET /im/approval-settings`、`PUT /im/approval-settings`、`GET /im/approval-cards/{approvalId}/preview`、`POST /im/callbacks/{channel}`。

## 业务与安全验收标准

1. **可插拔 `ApprovalChannel` 协议与确定性桩**：定义渠道插件抽象接口，提供 `feishu` / `wecom` / `dingtalk` 等适配实现与确定性沙盒回调桩，不发起真实外网请求。
2. **OAuth state 防伪与秘密零回显**：`ImBinding.start` 生成高熵单次 `oauth_state`，`oauth-callback` 严格校验 `state` 后完成绑定；`ImApprovalSetting` 中的 `callback_secrets_ciphertext` 使用 `AES-256-GCM` 密钥环加密落库，读接口仅返回掩码/已配置标记且拒收 `***` 掩码回写；`crosserp_agent` 数据库账号禁止读取 `im_approval_setting`。
3. **IM 回调五重安全门控与统一审批入口**：`POST /im/callbacks/{channel}` 依次校验：① 渠道 HMAC 签名与时间戳窗口（失败必须记 `SecurityEvent` 并拒绝 `403`）；② `im_callback_replay` `(channel, nonce)` 唯一约束防重放（重复回调幂等拒绝/只处理一次）；③ `ImBinding` 绑定关系与启用设置（含 `web_only_threshold_amount` 大额回网页拦截）；④ `content_hash` 内容哈希防篡改；⑤ 审批人实时有效权限与职责分离复核后，唯一调用平台内 `approvals.decide` 完成决策（所有 IM 写与回调均为 `critical`，严禁 AI 调用）。
