# 财务导入安全与幂等修复（FIX-2）

- 状态：待开工。依据：`P1-acceptance.md`（38c2aab 只读验收基线），规则见 `docs/tasks/rules.md`。

## 目标

修复越权导入、跨用户重复文件及撤销、业务先写后鉴权和自写幂等；D2：他人同键独立执行。

## 依赖及顺序

与 FIX-1 文件不交叉，可并行；FIX-3/5/4 依次在本块之后。共享组件若需变更要报依赖，不并行改 dispatcher。

## 改哪些文件（开工时核对实际路径）

- `src/crosserp/api/routers/fin_imports.py`
- `tests/api/test_fin_imports.py`、新增 `tests/api/test_fix2_import_security.py`
- 实际调用的 ingest/import service、repo（仅为将写操作移进 dispatcher、同事务和范围过滤所必需；开工列出精确路径）

## 验收标准与先红后绿测试

1. 越权导入先红：用户仅有店铺 A，文件产出 B 的 Settlement/OrderLine，必须 403 DATA_SCOPE_DENIED；全新 Session 验证业务行/批次/审计/undo 没有部分提交。混合 A+B 文件同样拒绝。
2. user1 导入、user2 重复上传同文件：user2 不能拿到无权的 user1 批次，也不能撤销 user1 的批次；断言 user1 状态/version/流水均不变。
3. 同一幂等键、不同身份、各自有权且不同文件：两次独立成功，各自同体回放原响应；不因键相同 404。替换 test_fin_imports.py:469 的错误断言，并保留跨用户不可见断言。
4. 同人同键异体 409；无权 404、未登录 401、回放前重新鉴权。文件 SHA-256 去重和请求幂等是两层机制，不能为了独立幂等取消文件去重。
5. 去掉 _reject_other_identity_key；import_file 的业务写只能在 business_action 内，鉴权/范围失败不留下数据；列表用统一范围函数，不能全量加载后 Python 过滤。
6. 撤销只针对本人有权批次；不使用目录不存在的 IngestBatch.import；通过目录动作 + EntityVersion/明确恢复契约记录正确前像。
7. 可选 meta 的语义明确：未使用则删，必需则 schema 强制，不能留无作用字段。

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
uv run pytest -q tests/api/test_fin_imports.py tests/api/test_fix2_import_security.py
```

## 不做什么

不补 P3 财务接口；不把所有重复文件都强行新建、不开放他人批次；不实现仓库范围。

## 共用硬约束（含禁止防御性编程）

- 遵守 `docs/tasks/rules.md` §2～8 和 `acceptance.md`；D1/D2/D3/D5 已定，D4 未定。
- 不以 `.get`、`getattr` 默认值、宽泛 try/except、静默跳过、空实现、兜底权限隐藏契约错误；必需字段直接访问，输入由明确 schema 校验。禁止放松安全断言。
- 禁止自行扩展权限点；范围未实现继续 fail-closed，绝不能回退 all。钱用万分位整数，时间存 UTC。
- 每块一个 grok、一个独立工作树；合回前固定 main/功能头哈希，检查差异，再跑 merge guard；独立只读验收 agent 写 `<块>-accept.txt`（只准通过/不通过，引用文件行号和提交）。豁免必须逐条解释，不得批量关闭规则。
- 不推送、不打标签、不改写历史，不提交 `_task/`、`last.txt`；不读改/重建/改名 `~/.crosserp/data.db`，不读 `.env`、密码或令牌，不用 5173/4173。删除数据先问 maken；MySQL 启动时间先问 maken。
- 测试只能用显式隔离 HOME 和临时 DB（路径先确认），不依赖业务库。MySQL 未运行写“未验证”，不得自行启动。
