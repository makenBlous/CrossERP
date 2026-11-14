# 本体加载器权限与风险契约（FIX-3）

- 状态：待开工。依据：`P1-acceptance.md`（38c2aab 只读验收基线），规则见 `docs/tasks/rules.md`。

## 目标

权限列表解析成 tuple/集合而不是 str(list)；接口权限必须是目录集合成员。风险档按明确前缀映射，D1 将 IngestBatch.create 改为中风险。

## 依赖及顺序

FIX-1/2 合回后；先于 FIX-5，再到 FIX-4。与 DOC-P2 不同时编辑设计 YAML。

## 改哪些文件（开工时核对实际路径）

- `src/crosserp/ontology/catalog/loader.py`、目录模型/类型声明
- `src/crosserp/platform/dispatcher.py`（_catalog_permission）
- `docs/design/08/ontology-entities.yaml:3169` 及 `src/crosserp/ontology/catalog/ontology-entities.yaml` 的对应行（同源副本一致）
- `tests/api/test_ontology_p0.py`、新增 `tests/test_fix3_catalog_contract.py`

## 验收标准与先红后绿测试

1. 先断言已核实错误样例：Sku.create、Warehouse.create、IngestBatch.project、ReplenishmentPlan.create、Notification.read 加载后的风险必须和 OpenAPI 一致，旧实现须失败。
2. 对所有 OpenAPI x-crosserp 动作逐操作比对目录风险；遇到真实设计冲突必须列明，不许忽略或替换预期。多个投影共享动作的风险冲突要显式记录并定稿。
3. 6 个列表权限动作正确保留各成员；端点权限属于集合通过、不属于则明确报错；标量权限正常；不允许 fallback 静默通过缺失目录动作。
4. D1 只改变 IngestBatch.create 的 riskTier 为中风险文本，权限列表和权限名不变；docs/src 两份目录逐字一致。
5. GET /ontology/actions 与 dry-run 正确展示并执行风险语义，medium 可预演、critical AI 拒绝；删除乱码/未知风险 fallback，未知值明确校验失败。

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
uv run pytest -q tests/api/test_ontology_p0.py tests/test_fix3_catalog_contract.py
```

## 不做什么

不重新命名权限、不重写业务导入、不顺手大范围修改目录内容。

## 共用硬约束（含禁止防御性编程）

- 遵守 `docs/tasks/rules.md` §2～8 和 `acceptance.md`；D1/D2/D3/D5 已定，D4 未定。
- 不以 `.get`、`getattr` 默认值、宽泛 try/except、静默跳过、空实现、兜底权限隐藏契约错误；必需字段直接访问，输入由明确 schema 校验。禁止放松安全断言。
- 禁止自行扩展权限点；范围未实现继续 fail-closed，绝不能回退 all。钱用万分位整数，时间存 UTC。
- 每块一个 grok、一个独立工作树；合回前固定 main/功能头哈希，检查差异，再跑 merge guard；独立只读验收 agent 写 `<块>-accept.txt`（只准通过/不通过，引用文件行号和提交）。豁免必须逐条解释，不得批量关闭规则。
- 不推送、不打标签、不改写历史，不提交 `_task/`、`last.txt`；不读改/重建/改名 `~/.crosserp/data.db`，不读 `.env`、密码或令牌，不用 5173/4173。删除数据先问 maken；MySQL 启动时间先问 maken。
- 测试只能用显式隔离 HOME 和临时 DB（路径先确认），不依赖业务库。MySQL 未运行写“未验证”，不得自行启动。
