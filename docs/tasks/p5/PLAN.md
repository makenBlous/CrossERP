# Stage 10（P5-BACKEND）全域实施路线规划（PLAN）

- **状态：** 已完成（全库 `201` 表、`0065_p5_hr_office_crm_ads_im` 单链头、新增 `77` 接口累计 **`535`** 个 `/api/v1` 接口已通过隔离 SQLite 全套门禁；MySQL 8.4 按 D4 路径 B 挂账待专用服务器补验）
- **依据：** [MASTER_PLAN.md](../MASTER_PLAN.md)、[SUBAGENT_SPEC.md](../SUBAGENT_SPEC.md)、[08 后端模块与 API 设计 v4](../../design/08-后端模块与API设计.md)（§4.11、§5.14、§5.15、§5.17、§5.18、§5.19、§8.1）、[OpenAPI 草案](../../design/08/openapi-draft.yaml)、[实体目录](../../design/08/ontology-entities.yaml)。
- **工程规则：** [rules.md](../rules.md)、[acceptance.md](../acceptance.md)、[任务总览](../README.md)。

## 1. 阶段总账与 4 窗口并发路线

Stage 10（`P5-BACKEND`）共计 **77 个新增 `/api/v1` 接口**，将全站 `/api/v1` 从 **`458` 推进至 `535`**（含 08 §5.18 `hr` 24 个 + §5.15 `crm` 24 个 + §5.19 `office` 15 个 + §5.14 `ads` 6 个 + §5.17 `im` 8 个），同时新增 **27 张业务表**（迁移 `0065_p5_hr_office_crm_ads_im`，`174 → 201` 表），按「串行底座 + 4 窗口正交并发 + 包级关账」交付：

| 批次 | 包含模块与单功能卡 | 接口数 | 迁移号 | 关键共用依赖与编排策略 |
|---|---|---|---|---|
| **串行底座 `S10-0`** | P5 拆卡与计划、27 张业务表 Schema 与单链迁移、`grant_{mysql,pg}.sql`、`src/crosserp/hr/scope.py`、`undo_restore.py` 14 个 `medium` 撤销注册 | — | `0065_p5_hr_office_crm_ads_im`（`174 → 201` 表） | **先串行合入集成工作树**：完成 Schema/迁移/授权/HR 范围与脱敏助手/14 个 `medium` 动作撤销处理器并通过所有守卫与迁移往返测试后，同步齐发 4 个正交并发窗口 |
| **并发窗口 1（`P5-01`）** | [P5-01a-hr-payroll](P5-01a-hr-payroll.md)（`hr`） | 24 | — | 组织树与部门停用、员工档案与离职联动、考勤导入、请假 `medium` 撤销、确定性算薪与规则版本校验、复核/提交/发布、薪资/证件字段脱敏与 `resolve_hr_scope` 隔离 |
| **并发窗口 2（`P5-02` 上半）** | [P5-02a-crm](P5-02a-crm.md)（`crm`） | 24 | — | CRM 看板、客户/线索/商机生命周期、线索转客户商机、赢单生成草稿 `SalesOrder`（修复断点 1）、联系人脱敏、跟进、工单与对外回复 `high` 审批、4 个 `medium` 撤销 |
| **并发窗口 3（`P5-02` 下半）** | [P5-02b-office-ads](P5-02b-office-ads.md)（`office` + `ads`） | 21 | — | 行政合同、固定资产全周期与折旧/处置凭证草稿 `high` 审批、公告草稿 `medium` 与发布 `critical`、用品领用扣减与撤销回加、广告导入/效果/分摊 `high` 审批 |
| **并发窗口 4（`P5-03`）** | [P5-03a-im-approvals](P5-03a-im-approvals.md)（`im`） | 8 | — | 可插拔 `ApprovalChannel` 协议、OAuth state 防伪绑定、AEAD 加密存储 `callback_secrets_ciphertext` 与 `crosserp_agent` 隔离、HMAC 验签、`(channel, nonce)` 防重放、调用统一审批 |
| **P5 包级关账** | 安全门禁、535 全站角色×AI 矩阵、三路径一致性、全量迁移往返 | 77（累计 535） | `0065_p5_hr_office_crm_ads_im` | 4 窗口合流后执行 `check_merge_guard.py`、535 接口 `21 角色×AI` 矩阵回归、三路径一致性、密钥扫描与隔离 SQLite 迁移往返关账（MySQL 8.4 按 D4 路径 B 挂账） |

## 2. 底座技术与安全边界要点

1. **三库可移植 Schema（`174 → 201` 表）**：27 张新表全部通过 `tests/guard/test_schema_portable.py` 检查；金额列均使用 `Money4`，比例列使用 `FxRate`，非金额列严禁包含 `amount`/`total`/`price`/`cost`/`fee`/`profit`/`revenue` 词根，字符串索引列 `<= 255`，时间列统一 `UtcDateTime()`（`DateTime(timezone=True)`）。
2. **密文表与 AI 隔离**：`im_approval_setting` 含 `callback_secrets_ciphertext` 密文列，严禁授予 `crosserp_agent` 读取权限；`grant_mysql.sql` 仅授予 26 张非密文新表 `SELECT`，`grant_pg.sql` 显式执行 `REVOKE SELECT ON TABLE public.im_approval_setting FROM crosserp_agent;`。
3. **HR 范围与字段脱敏（`src/crosserp/hr/scope.py`）**：`resolve_hr_scope` 严格基于 `permission_service.data_scope_filter` 解析 `all`/`department`/`self`（失败关闭），`apply_field_redaction` 调用 `iam_service.serialize(principal.effective_user_id, record, field_permissions)` 并按委托收窄裁剪。
4. **14 个中风险动作 24h 可撤销（`src/crosserp/catalog/undo_restore.py`）**：全部在 `_CUSTOM` 与 `_REVERSE` 注册，覆盖 `LeaveRequest`、`Customer`、`Lead`、`Opportunity`、`OfficeContract`、`Asset`、`Announcement`、`SupplyRequest`、`IngestBatch.cancel_ad_import`，确保通过 `ActionDispatcher` 实现 24h 撤销与事务原子联动。
5. **红线零容忍**：零 `float(...)`、零防御性回退（`.get(k, default)` / `: T | None = None` / `extra="allow"` 等）、`check_merge_guard.py` 0 未豁免命中、隔离 SQLite 迁移往返 + MySQL 8.4 按 D4 路径 B 探测挂账。
