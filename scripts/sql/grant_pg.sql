-- CrossERP PostgreSQL 18 权限模板。
-- 执行前把 __OWNER_PASSWORD__ / __APP_PASSWORD__ / __AGENT_PASSWORD__ 替换在临时文件里；不要提交替换后的文件。
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'crosserp_owner') THEN
    CREATE ROLE crosserp_owner LOGIN PASSWORD '__OWNER_PASSWORD__';
  ELSE
    ALTER ROLE crosserp_owner PASSWORD '__OWNER_PASSWORD__';
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'crosserp_app') THEN
    CREATE ROLE crosserp_app LOGIN PASSWORD '__APP_PASSWORD__';
  ELSE
    ALTER ROLE crosserp_app PASSWORD '__APP_PASSWORD__';
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'crosserp_agent') THEN
    CREATE ROLE crosserp_agent LOGIN PASSWORD '__AGENT_PASSWORD__';
  ELSE
    ALTER ROLE crosserp_agent PASSWORD '__AGENT_PASSWORD__';
  END IF;
END $$;

GRANT CONNECT ON DATABASE crosserp TO crosserp_app, crosserp_agent;
GRANT USAGE ON SCHEMA public TO crosserp_app, crosserp_agent;
GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO crosserp_owner;
GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO crosserp_owner;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO crosserp_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO crosserp_app;
GRANT SELECT ON TABLE public.alembic_version TO crosserp_app;
-- 显式列出业务表，授权覆盖守卫可在新增迁移时提醒补充。
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.approval, public.api_token,
  public.app_setting, public.app_user, public.audit_checkpoint, public.audit_export, public.brand,
  public.audit_head, public.audit_log, public.eval_run, public.export_artifact,
  public.fee, public.fee_reference, public.fx_rate, public.import_batch, public.issue,
  public.llm_alert, public.llm_budget, public.llm_call, public.llm_tool_call,
  public.category,
  public.idempotency_key, public.match, public.order_line, public.profit_snapshot, public.prompt_version,
  public.raw_row, public.recon_run, public.security_event, public.settlement,
  public.settlement_line, public.sku, public.sku_mapping, public.sku_cost, public.store, public.warehouse, public.batch, public.stock_balance, public.inventory_doc, public.inventory_doc_line, public.stock_count, public.stock_count_line, public.inventory_alert, public.listing, public.user_role,
  public.password_reset_token, public.file_object, public.job, public.document_link, public.delegation,
  public.user_session, public.voucher, public.voucher_line, public.entity_version,
  public.action_execution, public.entity_event, public.bundle, public.agent_undo,
  public.sales_order, public.sales_order_line, public.order_exception,
  public.sales_return, public.sales_return_line,
  public.carrier, public.rate_card,
  public.shipment, public.shipment_line, public.shipment_charge, public.tracking_event, public.freight_check,
  public.supplier, public.purchase_contract, public.purchase_order, public.purchase_order_line,
  public.rfq, public.rfq_line, public.rfq_quote, public.notification,
  public.purchase_receipt, public.purchase_receipt_line,
  public.purchase_return, public.purchase_return_line,
  public.supplier_score, public.supplier_statement,
  public.demand_factor, public.replenishment_plan, public.replenishment_plan_line,
  public.notify_subscription_set, public.notify_subscription, public.notify_rule, public.notify_channel,
  public.report, public.report_run,
  public.fx_rate_daily, public.settlement_split_line, public.cash_transaction, public.clearing,
  public.accounting_period, public.period_reopen_request, public.cogs_run, public.fx_revaluation,
  public.landed_cost_voucher, public.landed_cost_charge, public.landed_cost_allocation,
  public.opening_batch, public.opening_stock_line, public.opening_invoice_line,
  public.tax_site_config, public.vat_memo_line, public.vat_return, public.export_rebate_case,
  public.expense_policy, public.budget, public.expense_claim, public.employee_advance, public.travel_request,
  public.twin_snapshot, public.twin_drift, public.twin_scenario,
  public.model_config, public.autonomy_policy, public.agent_definition,
  public.agent_tool_reg, public.mcp_server, public.agent_thread, public.agent_message,
  public.agent_run, public.agent_run_step, public.agent_checkpoint,
  public.agent_suggestion, public.agent_task, public.agent_inbox_item,
  public.kb_space, public.kb_folder, public.kb_page, public.kb_page_version,
  public.kb_review, public.kb_qa_pair, public.kb_compile_run, public.kb_lint_finding,
  public.personal_file_record, public.onboarding_checklist, public.platform_auth,
  public.integration_import_staging, public.integration_sync_job,
  public.ledger_target_config, public.integration_log,
  public.hr_department, public.hr_employee, public.hr_attendance_record, public.hr_leave_request,
  public.hr_payroll_rule, public.hr_tax_deduction, public.hr_payroll_run, public.hr_payslip,
  public.crm_customer, public.crm_contact, public.crm_lead, public.crm_opportunity,
  public.crm_activity, public.crm_ticket, public.crm_customer_review,
  public.office_contract, public.office_asset, public.office_depreciation_run,
  public.office_announcement, public.office_supply, public.office_supply_request,
  public.ad_campaign, public.ad_spend_daily, public.ad_allocation,
  public.im_binding, public.im_approval_setting, public.im_callback_replay,
  public.dedup_candidate TO crosserp_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.iam_role,
  public.iam_permission_override, public.iam_temporary_grant, public.iam_field_policy,
  public.iam_data_scope_rule, public.user_store_grant, public.agent_store_scope,
  public.user_warehouse_grant, public.agent_warehouse_scope,
  public.iam_access_review, public.iam_sod_rule,
  public.iam_module_switch, public.iam_dictionary, public.iam_role_permission,
  public.iam_role_inheritance, public.iam_system_setting TO crosserp_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.approval_type,
  public.workflow_rule, public.audit_alert, public.retention_policy, public.audit_archive_run,
  public.cleansing_issue, public.mapping_rule, public.ingest_projection,
  public.cleansing_issue_transfer TO crosserp_app;
REVOKE UPDATE, DELETE ON TABLE public.audit_log FROM crosserp_app;
GRANT SELECT, INSERT ON TABLE public.audit_log TO crosserp_app;
REVOKE UPDATE, DELETE ON TABLE public.audit_head FROM crosserp_app;
GRANT SELECT, UPDATE ON TABLE public.audit_head TO crosserp_app;
REVOKE UPDATE, DELETE ON TABLE public.audit_checkpoint, public.audit_export FROM crosserp_app;
GRANT SELECT, INSERT ON TABLE public.audit_checkpoint, public.audit_export TO crosserp_app;
GRANT SELECT, INSERT ON TABLE public.eval_run TO crosserp_app;
REVOKE UPDATE, DELETE ON TABLE public.security_event FROM crosserp_app;
GRANT SELECT, INSERT ON TABLE public.security_event TO crosserp_app;
REVOKE UPDATE, DELETE ON TABLE public.stock_movement FROM crosserp_app;
GRANT SELECT, INSERT ON TABLE public.stock_movement TO crosserp_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.voucher, public.voucher_line,
  public.prompt_version, public.llm_call, public.llm_tool_call, public.llm_budget,
  public.llm_alert TO crosserp_app;
REVOKE DELETE ON TABLE public.app_user, public.user_role, public.user_session, public.api_token, public.app_setting FROM crosserp_app;
GRANT SELECT, INSERT, UPDATE ON TABLE public.app_user, public.user_role, public.user_session, public.api_token, public.app_setting TO crosserp_app;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO crosserp_agent;
GRANT SELECT ON TABLE public.approval, public.api_token, public.app_setting, public.app_user, public.brand,
  public.audit_checkpoint, public.audit_export, public.audit_head, public.audit_log,
  public.eval_run, public.export_artifact, public.fee, public.fee_reference, public.fx_rate,
  public.import_batch, public.idempotency_key, public.issue, public.llm_alert, public.llm_budget, public.llm_call,
  public.llm_tool_call, public.category, public.match, public.order_line, public.profit_snapshot,
  public.prompt_version, public.raw_row, public.recon_run, public.security_event,
  public.settlement, public.settlement_line, public.sku, public.sku_mapping, public.sku_cost, public.store, public.warehouse, public.batch, public.stock_balance, public.stock_movement, public.inventory_doc, public.inventory_doc_line, public.stock_count, public.stock_count_line, public.inventory_alert, public.listing,
  public.password_reset_token, public.file_object, public.job, public.document_link, public.delegation,
  public.user_role, public.user_session, public.voucher, public.voucher_line TO crosserp_agent;
GRANT SELECT ON TABLE public.entity_version, public.action_execution, public.entity_event, public.bundle,
  public.settlement, public.settlement_line, public.sku, public.sku_mapping, public.sku_cost, public.store, public.warehouse, public.listing,
  public.user_role, public.user_session, public.voucher, public.voucher_line,
  public.sales_order, public.sales_order_line, public.order_exception,
  public.sales_return, public.sales_return_line,
  public.carrier, public.rate_card,
  public.shipment, public.shipment_line, public.shipment_charge, public.tracking_event, public.freight_check,
  public.supplier, public.purchase_contract, public.purchase_order, public.purchase_order_line,
  public.rfq, public.rfq_line, public.rfq_quote, public.notification,
  public.purchase_receipt, public.purchase_receipt_line,
  public.purchase_return, public.purchase_return_line,
  public.supplier_score, public.supplier_statement,
  public.demand_factor, public.replenishment_plan, public.replenishment_plan_line,
  public.notify_subscription_set, public.notify_subscription, public.notify_rule, public.notify_channel,
  public.report, public.report_run,
  public.fx_rate_daily, public.settlement_split_line, public.cash_transaction, public.clearing,
  public.accounting_period, public.period_reopen_request, public.cogs_run, public.fx_revaluation,
  public.landed_cost_voucher, public.landed_cost_charge, public.landed_cost_allocation,
  public.opening_batch, public.opening_stock_line, public.opening_invoice_line,
  public.tax_site_config, public.vat_memo_line, public.vat_return, public.export_rebate_case,
  public.expense_policy, public.budget, public.expense_claim, public.employee_advance, public.travel_request,
  public.twin_snapshot, public.twin_drift, public.twin_scenario,
  public.autonomy_policy, public.agent_definition, public.agent_thread,
  public.agent_message, public.agent_run, public.agent_run_step,
  public.agent_checkpoint, public.agent_suggestion, public.agent_task,
  public.agent_inbox_item,
  public.kb_space, public.kb_folder, public.kb_page, public.kb_page_version,
  public.kb_review, public.kb_qa_pair, public.kb_compile_run, public.kb_lint_finding,
  public.personal_file_record, public.onboarding_checklist,
  public.integration_import_staging, public.integration_sync_job, public.integration_log,
  public.hr_department, public.hr_employee, public.hr_attendance_record, public.hr_leave_request,
  public.hr_payroll_rule, public.hr_tax_deduction, public.hr_payroll_run, public.hr_payslip,
  public.crm_customer, public.crm_contact, public.crm_lead, public.crm_opportunity,
  public.crm_activity, public.crm_ticket, public.crm_customer_review,
  public.office_contract, public.office_asset, public.office_depreciation_run,
  public.office_announcement, public.office_supply, public.office_supply_request,
  public.ad_campaign, public.ad_spend_daily, public.ad_allocation,
  public.im_binding, public.im_callback_replay,
  public.agent_undo,
  public.dedup_candidate,
  public.iam_role, public.iam_permission_override, public.iam_temporary_grant,
  public.iam_field_policy, public.iam_data_scope_rule, public.user_store_grant,
  public.agent_store_scope, public.user_warehouse_grant, public.agent_warehouse_scope,
  public.iam_access_review,
  public.iam_sod_rule, public.iam_module_switch, public.iam_dictionary,
  public.iam_role_permission, public.iam_role_inheritance, public.iam_system_setting TO crosserp_agent;
GRANT SELECT ON TABLE public.approval_type, public.workflow_rule, public.audit_alert,
  public.retention_policy, public.audit_archive_run, public.cleansing_issue,
  public.mapping_rule, public.ingest_projection, public.cleansing_issue_transfer TO crosserp_agent;
REVOKE SELECT ON TABLE public.app_user, public.user_session, public.api_token,
  public.model_config, public.agent_tool_reg, public.mcp_server,
  public.platform_auth, public.ledger_target_config,
  public.im_approval_setting FROM crosserp_agent;
GRANT SELECT ON TABLE public.eval_run, public.voucher, public.voucher_line,
  public.prompt_version, public.llm_call, public.llm_tool_call, public.llm_budget,
  public.llm_alert TO crosserp_agent;

ALTER DEFAULT PRIVILEGES FOR ROLE crosserp_owner IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO crosserp_app;
ALTER DEFAULT PRIVILEGES FOR ROLE crosserp_owner IN SCHEMA public
  GRANT SELECT ON TABLES TO crosserp_agent;



