# 审计 diff 必填契约（决策 46）（FIX-5）

- 状态：待开工。依据：`P1-acceptance.md`（38c2aab 只读验收基线），规则见 `docs/tasks/rules.md`。

## 目标

定义业务动作结果中的 before/after/diff 契约，消除 dispatcher.py:471–475 的 .get 默认值，错误不能伪装成成功审计。

## 依赖及顺序

FIX-3 合回后；必须先于 FIX-4；两者不得同时改 dispatcher。

## 改哪些文件（开工时核对实际路径）

- `src/crosserp/platform/dispatcher.py`、动作结果类型
- 所有调用此结果契约的 P0/P1 business_action（开工先列明清单，逐个迁移）
- 新增 `tests/test_fix5_audit_contract.py` 及相关 dispatcher 测试

## 验收标准与先红后绿测试

1. 先写失败测试：缺 before、after、diff 各一例必须契约报错并回滚，不能 get 默认值补齐。
2. 显式 None（新建无前像）和缺键区分；新建/更新/状态流转/删除各有真实 before/after/diff，不以 result 整体冒充 after。
3. 正常业务动作的审计包含 actor_type、on_behalf_of、request_id；错误路径无部分版本/审计/业务提交。
4. 覆盖实际路由调用，不只 unit fake；medium undo 用正确前像恢复，安全断言不改弱。
5. 全仓检索旧契约调用并逐项迁移；不保留双轨 fallback。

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
uv run pytest -q tests/test_fix5_audit_contract.py tests/api/test_sec_fix3.py tests/api/test_p0_undo.py
```

## 不做什么

不改审批语义、不新增接口、不用宽松异常捕获/空 diff 掩盖调用方遗漏。

## 共用硬约束（含禁止防御性编程）

- 遵守 `docs/tasks/rules.md` §2～8 和 `acceptance.md`；D1/D2/D3/D5 已定，D4 未定。
- 不以 `.get`、`getattr` 默认值、宽泛 try/except、静默跳过、空实现、兜底权限隐藏契约错误；必需字段直接访问，输入由明确 schema 校验。禁止放松安全断言。
- 禁止自行扩展权限点；范围未实现继续 fail-closed，绝不能回退 all。钱用万分位整数，时间存 UTC。
- 每块一个 grok、一个独立工作树；合回前固定 main/功能头哈希，检查差异，再跑 merge guard；独立只读验收 agent 写 `<块>-accept.txt`（只准通过/不通过，引用文件行号和提交）。豁免必须逐条解释，不得批量关闭规则。
- 不推送、不打标签、不改写历史，不提交 `_task/`、`last.txt`；不读改/重建/改名 `~/.crosserp/data.db`，不读 `.env`、密码或令牌，不用 5173/4173。删除数据先问 maken；MySQL 启动时间先问 maken。
- 测试只能用显式隔离 HOME 和临时 DB（路径先确认），不依赖业务库。MySQL 未运行写“未验证”，不得自行启动。
