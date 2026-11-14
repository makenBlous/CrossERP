# 合并前检查误报修复（FIX-1）

- 状态：待开工。依据：`P1-acceptance.md`（38c2aab 只读验收基线），规则见 `docs/tasks/rules.md`。

## 目标

修 `_collect`（scripts/check_merge_guard.py:647–651）在 main 合入功能树时把 main 新文件误算为功能新增的问题；不得降低 G1/G2/D1～3/S1～3 检查强度。

## 依赖及顺序

先做；可和 FIX-2 并行但按 README 逐块合回。后续所有修复的合并门禁依赖本块。

## 改哪些文件（开工时核对实际路径）

- `scripts/check_merge_guard.py`
- `tests/test_check_merge_guard.py`

## 验收标准与先红后绿测试

1. 在临时 git 仓库构造 main 新增文件、功能树合 main 的合并提交：旧实现误报、修复后不报 main 侧文件。必须比较功能归属，不能只把 commit~1 改名。
2. 同一测试再加入功能分支真正的 D/G/S 违规，仍必须命中并退出非 0；功能树合 main 后违规不能消失。
3. 自检 fixture 的豁免只能精确到测试数据位置；不能整文件/整个 tests/ 目录排除，保留真实违规检测。
4. 覆盖普通提交、merge、重复 merge、无变化、明确 head；逐条复查历史命中，不把所有旧命中都叫误报。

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
uv run pytest -q tests/test_check_merge_guard.py
```

## 不做什么

不改业务、权限和 dispatcher；不为 4db5c7b 的真实命中自动豁免。

## 共用硬约束（含禁止防御性编程）

- 遵守 `docs/tasks/rules.md` §2～8 和 `acceptance.md`；D1/D2/D3/D5 已定，D4 未定。
- 不以 `.get`、`getattr` 默认值、宽泛 try/except、静默跳过、空实现、兜底权限隐藏契约错误；必需字段直接访问，输入由明确 schema 校验。禁止放松安全断言。
- 禁止自行扩展权限点；范围未实现继续 fail-closed，绝不能回退 all。钱用万分位整数，时间存 UTC。
- 每块一个 grok、一个独立工作树；合回前固定 main/功能头哈希，检查差异，再跑 merge guard；独立只读验收 agent 写 `<块>-accept.txt`（只准通过/不通过，引用文件行号和提交）。豁免必须逐条解释，不得批量关闭规则。
- 不推送、不打标签、不改写历史，不提交 `_task/`、`last.txt`；不读改/重建/改名 `~/.crosserp/data.db`，不读 `.env`、密码或令牌，不用 5173/4173。删除数据先问 maken；MySQL 启动时间先问 maken。
- 测试只能用显式隔离 HOME 和临时 DB（路径先确认），不依赖业务库。MySQL 未运行写“未验证”，不得自行启动。
