# P1 包级独立验收（FIX-6）

> **执行编排覆盖声明（2026-11-27 生效）：** 本任务纳入 [MASTER_PLAN.md](../../MASTER_PLAN.md) `Stage 1 (P1-CLOSE)` 执行；调度方式改用内置 Subagent，迁移往返测试实际路径为 `tests/integration/test_migrations.py`；按 maken 2026-11-27 拍板（路径 B：专用服务器部署 MySQL），未配置专用服务器连接串前先凭隔离 SQLite 矩阵 + 三路径 + SQLite 迁移往返放行推进下一阶段，MySQL 8.4 项如实记「未验证（待专用服务器就绪后补验）」并挂账于 [PROJECT_MEMORY.md](../../../PROJECT_MEMORY.md)。

- 状态：已完成 SQLite 包级独立验收并放行（MySQL 8.4 按路径 B 挂账待专用服务器补验）。依据：`P1-acceptance.md`（38c2aab 只读验收基线）与 2026-11-27 [SUBAGENT_SPEC.md](../../SUBAGENT_SPEC.md)，规则见 `docs/tasks/rules.md`。

## 完成记录（2026-11-27 Stage 1 `P1-CLOSE`）

- **新增包级回归**：`tests/api/test_p1_role_ai_matrix.py`（`6 passed`，覆盖 P1 全 67 接口 × 21 角色 × AI 开/关、店铺空/跨店范围、`sku.cost:read` 裁剪）、`tests/api/test_p1_three_paths.py`（5 项测试覆盖 4 个三路径动作 + 27 个双路径原因清单 + `RF-3` 撤权幂等拦截）。
- **捕获并修复生产缺陷（`2b76261`）**：修复 `SkuMapping.confirm`、`SkuCost.create` 在 `_defer_high_risk` 前未校店铺范围及无 `storeId` 投射跳过范围校验的安全漏洞，补齐 `Sku.update` 投射与 `SkuCost.create` 在 `auto_effective` 分支真实落库（联合 `fix2`/`fix4`/`catalog` 相关测试 `56 passed`）。
- **迁移与守卫**：隔离 SQLite 下 `tests/integration/test_migrations.py` `6 passed`（74 表往返），`check_merge_guard.py --base 5943f00 --head 84b5595` 退出码 `0`，独立只读终审结论为 `通过`。MySQL 8.4：`未验证（待专用服务器部署就绪后补验）`。

## 目标

补齐 P1 64 接口的角色×AI、安全/回放/审批/撤销和三条路径一致性证据，完成双库迁移往返；全量 pytest 不替代这些。

## 依赖及顺序

FIX-1～5 全部合回；和不改验收文件的 DOC-P2/P2-00 可以并行，但 P1 未验收通过不能称关闭。D4 未定：MySQL 启动先问 maken。

## 改哪些文件（开工时核对实际路径）

- 新增 P1 包级测试（例如 `tests/api/test_p1_role_ai_matrix.py`、`test_p1_three_paths.py`）
- 迁移测试仅必要修正，禁止弱化断言
- `<块>-accept.txt` 与 P1 独立验收报告，更新 docs/tasks 状态和项目记忆（与 FIX-0 不并行同文件）

## 验收标准与先红后绿测试

1. 21 角色×AI 开/关 × P1 64 接口建立逐项清单；不适用项写理由，不能只测 35 IAM 服务方法。覆盖权限/空范围/越界写/字段权限/高风险审批/中风险 undo。
2. 三路径（人工 HTTP、AI/agent 执行、导入投射）同动作按同身份与范围比对：权限、风险、审批、版本、审计、幂等、金额、落库结果一致；只适用两条的动作显式标 N/A。
3. 把 FIX-2/3/4/5 先红后绿复现测试收进回归清单；安全断言无放松。
4. SQLite 迁移 upgrade head → downgrade base → upgrade head；MySQL 在 maken 同意启动后用一次性隔离库重复往返及 -m db，禁止业务库。
5. MySQL 未运行时写未验证，并列 P1 关闭阻塞；不得把 709 passed 自述当证据。
6. 独立只读 agent 在固定合并头出具文件行号+commit 证据；结论仅通过/不通过。缺必测项即不通过，未验证不可包装通过。

## 验收命令

```bash
# HOME 指向新建临时目录，DB 显式指向临时测试库；不得继承业务数据库地址
uv run ruff check .
uv run mypy src
uv run python scripts/check_api_contract.py
uv run python scripts/check_grants.py
uv run python scripts/check_doc_links.py
uv run python scripts/check_merge_guard.py --base <切出点> --head <功能头>
```
下列测试命令中的新测试文件由本任务先编写：先在旧实现上红，再修到绿。保存命令、失败原因、通过输出；不得只改测试让它绿。

```bash
uv run pytest -q tests/api/test_p1_role_ai_matrix.py tests/api/test_p1_three_paths.py
uv run pytest -q tests/test_migrations.py
# maken 确认后，在一次性 MySQL 测试库：
uv run pytest -q -m db
```

## 不做什么

不自行启动 MySQL、不跑真实样本/业务库、不用 30 分钟全量代替包级检查；全量测试另经同意安排。

## 共用硬约束（含禁止防御性编程）

- 遵守 `docs/tasks/rules.md` §2～8 和 `acceptance.md`；D1/D2/D3/D5 已定，D4 未定。
- 不以 `.get`、`getattr` 默认值、宽泛 try/except、静默跳过、空实现、兜底权限隐藏契约错误；必需字段直接访问，输入由明确 schema 校验。禁止放松安全断言。
- 禁止自行扩展权限点；范围未实现继续 fail-closed，绝不能回退 all。钱用万分位整数，时间存 UTC。
- 每块一个 grok、一个独立工作树；合回前固定 main/功能头哈希，检查差异，再跑 merge guard；独立只读验收 agent 写 `<块>-accept.txt`（只准通过/不通过，引用文件行号和提交）。豁免必须逐条解释，不得批量关闭规则。
- 不推送、不打标签、不改写历史，不提交 `_task/`、`last.txt`；不读改/重建/改名 `~/.crosserp/data.db`，不读 `.env`、密码或令牌，不用 5173/4173。删除数据先问 maken；MySQL 启动时间先问 maken。
- 测试只能用显式隔离 HOME 和临时 DB（路径先确认），不依赖业务库。MySQL 未运行写“未验证”，不得自行启动。
