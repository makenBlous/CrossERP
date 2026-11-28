# P4-02a — 知识空间、ACL、文档版本、附件与发布审核（16 接口）

- **所属功能包：** [P4-02-knowledge](P4-02-knowledge.md) | [Stage 8 总览](PLAN.md)
- **状态：** 已完成（已合入并完成隔离 SQLite 包级关账；MySQL 8.4 按 D4 路径 B 挂账）
- **写集：** `src/crosserp/kb/space_doc_service.py`、`src/crosserp/api/routers/kb_core.py`、`tests/api/test_p4_kb_core.py`

## 接口清单（16 个）

`GET /kb/spaces`、`GET /kb/spaces/{id}`、`PUT /kb/spaces/{id}/acl`、`PUT /kb/spaces/{id}/members`、`POST /kb/spaces/{id}/folders`、`PATCH /kb/folders/{id}`、`GET /kb/docs`、`POST /kb/docs`、`GET /kb/docs/{id}`、`GET /kb/docs/{id}/versions`、`POST /kb/docs/{id}/versions`、`POST /kb/docs/{id}/submit`、`POST /kb/docs/{id}/archive`、`POST /kb/docs/{id}/attachments`、`GET /kb/reviews`、`POST /kb/reviews/{id}/decide`。

## 逐条验收标准

1. 空间 ACL 与财务专属空间（`finance_only`）严格隔离，无权空间返回 `404`。
2. 敏感空间或 `finance_only` 文档读取（`GET /kb/docs/{id}`）必须写入审计日志。
3. 提交发布时，配置了审核人则进 `pending` 审核单且本人不能自审；未配置审核人则直接生效（`published`）并记录 `auto_published` 留痕；Agent 调用只进草稿/待审。
4. 6 个中风险动作经 `ActionDispatcher` 支持 24h 撤销并写入每日摘要。
