# 09 — P4 DeerFlow SDK 独立 Worker 抛弃型技术探针实测报告（`P4-00-SPIKE`）

- **状态：** 已完成实测（Stage 7，`2026-11-28` Asia/Shanghai）
- **基线提交：** `main @ 46d6b2f`（全库 146 表 / 356 `/api/v1` 接口 / 前端 152 页双跑通过）
- **设计依据：** [08 后端模块与 API 设计 v4（第 10 章、第 11.2 节）](08-后端模块与API设计.md)、[ADR 0008：DeerFlow SDK 嵌入独立 worker](../adr/0008-deerflow-embedded-worker.md)
- **探针纪律：** 所有实验脚本、独立 `worker-venv`、临时 SQLite 库均在 `%TEMP%\cx-pw\sdd\stage7-spike\` 隔离执行，验收后已彻底删除，**零探针代码进入主仓**。

---

## 1. 探针目标与三路并发实测概览

为确保 `Stage 8 (P4-BACKEND, 102 新接口)` 在不修改设计、不误判依赖和环境的前提下平滑落地，本探针拆分为 3 路正交实验并实跑取证：

| 探针编号 | 验证主题 | 关键实测结论 |
|---|---|---|
| **`SPIKE-1`** | GitHub/PyPI 可达性、依赖规模盘点、独立 `worker-venv` 与 `src/crosserp` 共享 | `deerflow-harness` 未上 PyPI（404），需 Git/本地 wheel（解析共 `350` 包）；**严禁跨 Python 次版本挂载 `site-packages`**；采用 `AgentRuntimeAdapter` 协议彻底解耦离线确定性 Harness 与生产 `DeerFlowSdkAdapter` |
| **`SPIKE-2`** | 零 bash/沙箱工具白名单、`authz_attributes` 不可扩权透传、守卫中断与 `AES-256-GCM` | 揭示 `'exec'` 子串匹配误杀 `crosserp_execute` 风险（改词边界分词+白名单）；实证 `ActionDispatcher` + `ToolGuardMiddleware` 对权限漂移/注销/委托撤销/AI 关闭秒级拦截；`.venv` 已含 `cryptography==50.0.2` 开箱实现 AEAD 与密文轮换 |
| **`SPIKE-3`** | 隔离端口 `18131` `FakeOpenAISSE` 桩与原生 SQLAlchemy 三库通用 Checkpoint | `FakeOpenAISSE` 两轮 `delta.tool_calls` 分片聚合闭环 `32.4 ms`；原生 SQLAlchemy 3 表模型（SQLite/MySQL 8.4/PG 通用）`1–4 ms` 单步原子提交与 `expected_version` 乐观锁完胜社区 `langgraph-checkpoint-mysql` |

---

## 2. `SPIKE-1`：依赖可达性、包规模与独立 Worker venv 实测

### 2.1 网络可达性与本地包盘点

1. **现有 `.venv` 环境**：Python `3.14.10`（`cp314-win_amd64`），已安装 `httpx==0.28.1`、`pydantic==2.14.2`、`pydantic-ai-slim==2.66.0`、`sqlalchemy==2.1.6`、`fastapi==0.162.0`、`cryptography==50.0.2`、`openai==3.46.0`、`alembic==1.20.1`、`mcp==2.3.0`；`langchain*`、`langgraph*`、`deerflow*` 均未安装。
2. **公网可达性探测（`HEAD`，5s 超时）**：
   - `https://github.com/bytedance/deer-flow` → `HTTP 200`（`983 ms`）
   - `https://pypi.org/pypi/langgraph/json` → `HTTP 200`（`295 ms`，`langgraph==1.2.24`）
   - `https://pypi.org/pypi/langchain/json` → `HTTP 200`（`langchain==1.5.2`）
   - `https://pypi.org/pypi/deerflow-harness/json` / `deer-flow` / `deerflow-extension-api` → 均 **`HTTP 404`**（未发布到 PyPI，必须从 Git checkout 或预打包 wheel 安装）。
3. **本地 `uv` 缓存与依赖解析**：
   - 本机 `uv cache` 已有 `bytedance/deer-flow`（commit `58fc5bd5b8e6ea46`）构建缓存的 `deerflow_harness-2.2.0-py3-none-any.whl` 与 `deerflow_extension_api-0.2.9-py3-none-any.whl`。
   - 对独立 Python `3.12` `worker-venv` 运行 `uv pip install --dry-run` 联合解析主仓 `pyproject.toml` + 上述两个 DeerFlow wheel：**总计解析 `350 packages in 214ms`**（`294 packages` 待安装），验证了 **ADR 0008「绝不将其塞入 FastAPI API 主进程 `.venv`」的必要性**。

### 2.2 独立 Worker venv 共享 `src/crosserp` 实测（含关键 ABI 坑点）

在隔离目录用 `uv venv --python 3.12`（`3.12.11`, `cp312-win_amd64`）实测三种方式：

1. **跨版本 `.pth` 复用主 `.venv\Lib\site-packages`（失败）**：由于主 `.venv` 为 `cp314` 而新建 venv 为 `cp312`，加载 `pydantic_core._pydantic_core.cp314-win_amd64.pyd` 立刻触发 `ImportError`。
2. **独立安装匹配自身 Python 版本的依赖 + `.pth` 仅指向 `D:\make\write\work\CrossERP\src`（成功）**：
   - 进程内 `__import__` 耗时：`crosserp.db.schema`（146 表）`567.04 ms`（子进程 `1086 ms`），`crosserp.platform.permissions` `1098.45 ms`（子进程 `1761 ms`），`crosserp.platform.dispatcher` `1155.88 ms`（子进程 `1721 ms`），`Base.metadata.create_all` `85.27 ms`。
   - **路径更正**：主仓**不存在** `crosserp.catalog.dispatcher`，统一动作执行器位于 **`crosserp.platform.dispatcher`（`ActionDispatcher`）**。

---

## 3. `SPIKE-2`：零代码执行、权限收窄、守卫中断与 `AES-256-GCM` 实测

### 3.1 四项红线实测全部通过

1. **零 `bash` / 文件沙箱 / Docker 工具白名单（重要避坑）**：
   - **实测踩坑**：若对黑名单关键字 `'exec'` 做朴素子串匹配，**会误杀 08 v4 第 10.1 节规定的标准业务工具名 `crosserp_execute`**。
   - **定案规则**：采用「驼峰+非字母数字**词边界分词**黑名单（`bash`, `shell`, `exec`, `subprocess`, `sandbox`, `filesystem`, `docker`, `code_exec`） + 受限工具组黑名单（`file:read`, `file:write`, `stdio_mcp` 等） + `execution_mode == "in_process"` + 精确名称白名单（5 个 `crosserp_*` 工具 + `ask_clarification` / `present_files` / `task`）+ 子智能体白名单（仅 `general-purpose`）+ 配置强制关闭 `allow_host_bash` / `skill_evolution` / `stdio` MCP」。
2. **`authz_attributes` 不可扩权透传与真实 `ActionDispatcher` 联动**：
   - 基于隔离内存 SQLite + 主仓 `IAMService` 与 `ActionDispatcher._identity_and_scope()` 实测：子智能体权限严格按 `principal.permissions ∩ parent_delegation_scope ∩ requested_narrow_scope` 计算；申请超集权限（`journal_entry:approve`）或越过父委托边界（`report:read`）以及被收窄后调用 `journal_entry:create` 或伪造 `parent_permissions`，均触发 `ErrorCode.DELEGATION_SCOPE_EXCEEDED`。
   - **表字段差距发现**：当前 `src/crosserp/db/schema.py` 的 `Delegation` 表缺少 `thread_id`、`permissions_epoch`、`max_autonomy`、`last_seen_at`、`updated_at` 等 08 v4 字段，需在 P4 Alembic 迁移补齐。
3. **`ToolGuardMiddleware` 实时作废与步骤间中断**：
   - 构造 3 步工具链（`crosserp_query` -> `crosserp_dry_run` -> `crosserp_execute`），在 Step 0 完成后注入 4 类失效事件（`IAMService.set_override()` 触发权限版本递增 / 全局 `ai_mode='off'` / `Delegation` 撤销 / 调用主仓 `revoke_session()` + `on_session_revoked()` 注销会话），Step 1 调用前无缓存回查 DB 均被立即阻断并终止 Step 2（分别返回 `PERMISSION_DRIFT`、`AI_MODE_OFF`、`DELEGATION_REVOKED`、`SESSION_REVOKED` 内部守卫码；对外按 08 v4 第 10.5 节统一脱敏）。
4. **`AES-256-GCM` 密钥加解密、篡改检测、轮换与零回显**：
   - 实测 `.venv` 已安装 `cryptography==50.0.2`（无需 `pycryptodome`），P4 需在 `pyproject.toml` 显式声明 `cryptography>=44`。
   - 实测密文格式 `<key_ver>:<base64url(12B_random_nonce + ciphertext + 16B_gcm_tag)>` + `aad=b"crosserp:model_config:v1"`；篡改密文/Tag 或 AAD 均抛 `InvalidTag`；支持主密钥从 `v1` 轮换至 `v2` 并淘汰旧密钥；Pydantic `SecretStr` 结合异常脱敏拦截 `"sk-****"` 掩码误回写，响应仅返回 `hasApiKey` 与 `maskedApiKey`。

---

## 4. `SPIKE-3`：本地确定性 `FakeOpenAISSE` 与 Checkpoint 实测对比

### 4.1 本地确定性 `FakeOpenAISSE` 桩（隔离端口 `18131`）

使用主仓已有 `fastapi==0.162.0 + uvicorn==0.54.0 + httpx==0.28.1` 启动本地 SSE 服务桩并完成流式客户端全链路验证：
- 服务启停耗时 `59.8 ms`，`finally` 释放后 `connect_ex=10061`；
- 场景 1（纯文本 SSE + `usage` + `[DONE]`）：`7` 个 chunk，TTFT `41.5 ms`，总耗时 `41.8 ms`；
- 场景 2（`delta.tool_calls` 分片 JSON + 第二轮 `role="tool"` 收尾回复）：Round 1 `18.0 ms` + Round 2 `14.4 ms` = 两轮全闭环 **`32.4 ms`**，完全满足 P4 自动化测试零外网、零非确定性 LLM 波动的验收标准。

### 4.2 原生 SQLAlchemy 通用 Checkpoint vs `langgraph-checkpoint-mysql`

1. **包可用性实测**：当前 `.venv` **未安装** `langgraph`、`langgraph-checkpoint`、`langgraph-checkpoint-mysql`、`langgraph-checkpoint-sqlite`、`pymysql` 或 `aiomysql`。
2. **原生 SQLAlchemy 3 表模型（`agent_runs` + `agent_steps` + `agent_checkpoints`）实测**：
   - 采用 `Uuid()`、`String(32/64)`、`Integer`、`JSON()`、`Text().with_variant(mysql.MEDIUMTEXT(), "mysql")`、`UtcDateTime()` 与 `_NAMING` 约定，成功通过 `sqlite`、`mysql_8_4`、`postgresql_18` 三方言 DDL 编译；
   - 建表 `5.98 ms`，单步原子提交与断点恢复均 **`1.18–3.92 ms`**，多线程同时抢占 `expected_version` 乐观锁（`Barrier(2)` 并发）准确实现 1 成功（`rowcount=1`）+ 1 冲突（`rowcount=0`），总耗时 `1.76 ms`。

---

## 5. `Stage 8 (P4-BACKEND)` 6 项工程拍板结论

1. **Worker 运行时解耦协议**：定义 `crosserp.agent.worker_adapter::AgentRuntimeAdapter` 统一抽象，测试与无外网默认使用纯本地 `DeterministicWorkerAdapter`，生产可配切换延迟导入的 `DeerFlowSdkAdapter`（连接锁定的 `deerflow_harness-2.2.0` + `deerflow_extension_api-0.2.9` 离线 wheelhouse）。
2. **Python 环境与包共享**：`worker-venv` 严禁跨 Python 次版本挂载主 `.venv\Lib\site-packages`；仅通过 `.pth` / `-e --no-deps` 共享 `src/`，并在部署基线统一锁定 Python 小版本（推荐 `3.12` 或统一与主 `.venv` 对齐）。
3. **零代码执行双层防线**：采用词边界分词黑名单（避开误杀 `crosserp_execute`）+ `execution_mode=="in_process"` + 精确白名单，且在工具中间件拦截非 `general-purpose` 子智能体。
4. **委托扩展与实时作废**：在 P4 Alembic 迁移补齐 `delegation` 表的 `thread_id`、`permissions_epoch`、`max_autonomy`、`last_seen_at`、`updated_at`；由 `CrossErpGuardMiddleware` 在每次模型/工具调用前零缓存回查 DB。
5. **模型密钥存储与零回显**：在 `pyproject.toml` 显式声明 `cryptography>=44`，采用 `AES-256-GCM` + 多版本密钥环 + `AAD` 绑定，API 入参用 `SecretStr` 且拒绝 `****` 掩码提交。
6. **Checkpoint 与 SSE 测试桩选型**：业务级对话/运行/检查点与乐观锁**全面采用原生 SQLAlchemy 三库通用表模型并纳入 Alembic 单链**（不采用 `langgraph-checkpoint-mysql`）；若生产启用 DeerFlow SDK 内部图缓存，仅使用本地 SQLite 作临时过程缓存；P4 自动化集成测试统一复用确定性 `FakeOpenAISSE` 桩。
