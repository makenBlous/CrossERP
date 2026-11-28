# P5-01a — 人事组织、考勤请假与算薪发薪（24 接口）

- **所属功能包：** [P5-01-hr-payroll](P5-01-hr-payroll.md) | [Stage 10 总览](PLAN.md)
- **状态：** 已完成（`S10-1` 交付 24 接口并对齐 `_dispatcher` `ai_mode` 联动，独立验收通过）
- **写集：** `src/crosserp/hr/`、`src/crosserp/api/routers/hr.py`、`tests/api/test_p5_hr_payroll.py`

## 接口清单（24 个）

`GET /hr/departments`、`POST /hr/departments`、`POST /hr/departments/{id}/deactivate`、`GET /hr/employees`、`POST /hr/employees`、`GET /hr/employees/{id}`、`PATCH /hr/employees/{id}`、`POST /hr/employees/{id}/status`、`GET /hr/attendance`、`POST /hr/attendance/imports`、`GET /hr/leave-requests`、`POST /hr/leave-requests`、`GET /hr/payroll-runs`、`POST /hr/payroll-runs/calculate`、`GET /hr/payroll-runs/{id}`、`POST /hr/payroll-runs/{id}/review`、`POST /hr/payroll-runs/{id}/submit`、`POST /hr/payroll-runs/{id}/publish-payslips`、`GET /hr/payroll-rules`、`POST /hr/payroll-rules`、`POST /hr/payroll-rules/{id}/verify`、`GET /hr/tax-deductions`、`POST /hr/tax-deductions`、`GET /hr/payslips/mine`。

## 业务与安全验收标准

1. **部门与员工生命周期**：`Department.deactivate` 前检查是否存在未迁出在职员工（存在时拒绝 `409`）；`Employee.status` 离职流转同步停用对应 `AppUser` 账号、解绑 `ImBinding` 并校验/回收名下已领用 `OfficeAsset`。
2. **数据范围与敏感字段脱敏**：全模块基于 `src/crosserp/hr/scope.py` 的 `resolve_hr_scope`（`all`/`department`/`self` 失败关闭）与 `apply_field_redaction` 裁剪 `baseSalaryAmount`/`idNumber`/`bankAccount` 等敏感字段；`Employee.get`、`PayrollRun.list/get`、`TaxDeduction.list`、`Payslip.read_mine` 均写敏感读审计日志；`Payslip.read_mine` 严格仅返回本人记录。
3. **规则核实与确定性算薪**：`PayrollRun.calculate` 必须校验 `HrPayrollRule.verified == True`（未核实抛出 `UNVERIFIED_RULE_VERSION`），使用 `Money` / `Decimal` 确定性计算并落库 `rule_version` 与 `input_hash`；`review` 调整须填原因并重算；`submit` 与 `publish_payslips` 经 `ApprovalGateway` 校验职责分离（发起人/复核人不可自审）并生成工资凭证草稿（走 `ledger/write_service.py`）。
4. **AI 风险档与撤销**：`LeaveRequest.create` 为 `medium`（L3 自动执行并支持 `LeaveRequest.cancel_draft` 24h 撤销），其余 11 个 HR/算薪/规则写动作均为 `critical`（仅真人，AI 拒绝 `403`）。
