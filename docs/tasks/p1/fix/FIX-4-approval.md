# 审批通过后的业务生效（FIX-4）

- 状态：待开工。依据：`P1-acceptance.md`（38c2aab 只读验收基线），规则见 `docs/tasks/rules.md`。

## 目标

对 P1 high 动作建立明确可执行目标：正确实体 target_id、approval.decided 到动作恢复/执行、权限与范围回查，审批不再只改状态。

## 依赖及顺序

FIX-3 → FIX-5 合回后才能做（共享 dispatcher）。P2 所有 high 动作依赖本块。

## 改哪些文件（开工时核对实际路径）

- `src/crosserp/approval/gateway.py`与事件执行/工厂
- `src/crosserp/platform/dispatcher.py`
- P1 7 个 high 动作相关路由/服务及测试
- `tests/api/test_p0_audit_approval_api.py`、新增 `tests/api/test_fix4_approval_effect.py`

## 验收标准与先红后绿测试

1. 先复现费用映射 confirm：审批前 verified=False/version=1；批准后全新 Session 见 verified=True 且版本推进；target_id 为规则 id，不是 MappingRule.confirm。旧实现必须红。
2. 逐一覆盖 MappingRule.confirm、fx-rates create、column-maps PUT、ingest mapping-rules PUT、SkuCost.create、SkuMapping.confirm、ReconIssue.draft_voucher；每个都有批前不变、批后实际业务变化断言。
3. required / auto_effective / awaiting_initiator 分流正确；AI 高风险无审批人仍需本人确认，人无审批人可按规则生效留原因，不可自批。
4. 拒绝不生效，重复批准/重复事件只执行一次；审批对象和 payload 版本绑定，权限收回/范围变化/expectedVersion 冲突不得写入。
5. 生效业务、版本、审计、事件记录事务一致；业务失败不能留下“审批已成功且业务未变”的假结果。
6. 审计区分提交人/被代表人/审批人，继承其当前权限；不能以审批人身份给发起人扩权。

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
uv run pytest -q tests/api/test_fix4_approval_effect.py tests/api/test_p0_audit_approval_api.py
```

## 不做什么

不补 P3 会计功能，不把 high 降为 medium，不绕过审批直接执行。

## 共用硬约束（含禁止防御性编程）

- 遵守 `docs/tasks/rules.md` §2～8 和 `acceptance.md`；D1/D2/D3/D5 已定，D4 未定。
- 不以 `.get`、`getattr` 默认值、宽泛 try/except、静默跳过、空实现、兜底权限隐藏契约错误；必需字段直接访问，输入由明确 schema 校验。禁止放松安全断言。
- 禁止自行扩展权限点；范围未实现继续 fail-closed，绝不能回退 all。钱用万分位整数，时间存 UTC。
- 每块一个 grok、一个独立工作树；合回前固定 main/功能头哈希，检查差异，再跑 merge guard；独立只读验收 agent 写 `<块>-accept.txt`（只准通过/不通过，引用文件行号和提交）。豁免必须逐条解释，不得批量关闭规则。
- 不推送、不打标签、不改写历史，不提交 `_task/`、`last.txt`；不读改/重建/改名 `~/.crosserp/data.db`，不读 `.env`、密码或令牌，不用 5173/4173。删除数据先问 maken；MySQL 启动时间先问 maken。
- 测试只能用显式隔离 HOME 和临时 DB（路径先确认），不依赖业务库。MySQL 未运行写“未验证”，不得自行启动。
