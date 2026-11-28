# P4-02b — 知识检索、编译、体检、实体页、个人档案与新人上手（19 接口）

- **所属功能包：** [P4-02-knowledge](P4-02-knowledge.md) | [Stage 8 总览](PLAN.md)
- **状态：** 已完成（已合入并完成隔离 SQLite 包级关账；MySQL 8.4 按 D4 路径 B 挂账）
- **写集：** `src/crosserp/kb/compile_onboarding_service.py`、`src/crosserp/api/routers/kb_compile_onboarding.py`、`tests/api/test_p4_kb_compile_onboarding.py`

## 接口清单（19 个）

`GET /kb/search`、`GET /kb/qa`、`POST /kb/qa/suggest`、`GET /kb/expiring`、`POST /kb/index/rebuild`、`GET /kb/docs/{id}/sources`、`POST /kb/compile-runs`、`GET /kb/compile-runs/{id}`、`GET /kb/lint-findings`、`POST /kb/lint-runs`、`POST /kb/lint-findings/{id}/dismiss`、`GET /kb/entity-pages/{type}/{id}`、`GET /kb/graph`、`GET /kb/personal/{employeeId}`、`POST /kb/personal/{employeeId}/files`、`POST /kb/personal/{employeeId}/files/{id}/download`、`GET /onboarding/me`、`PUT /onboarding/checklists/{id}`、`POST /onboarding/ask`。

## 逐条验收标准

1. `GET /kb/search` 与 `GET /kb/graph` 严格按 `kb/acl.py` 过滤无权空间，Web 与 Agent 过滤结果一致。
2. `GET /kb/docs/{id}/sources` 无来源实体读权限时 `visible=false` 且仅显示 `"无权查看"` 不泄密。
3. `GET /kb/entity-pages/{type}/{id}` 先校验目标实体读权限，再校验知识空间 ACL。
4. `GET /kb/personal/{employeeId}` 与下载仅本人或人事可读并记敏感读审计，跨人返 `404`。
