"""CrossERP 强制模拟数据重置与全业务域高逼真演示播种引擎。"""

# 中文演示业务文本与说明使用全角标点。
# ruff: noqa: RUF002

from __future__ import annotations

import importlib
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from datetime import timezone as fixed_timezone
from pathlib import Path
from typing import Any, cast
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import delete, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from crosserp.audit.log import append as append_audit
from crosserp.auth.passwords import hash_password
from crosserp.auth.roles import Role
from crosserp.config import load_settings
from crosserp.connectors.generic_mapped.mapping import load_mapping, mappings_dir
from crosserp.connectors.importer import import_file
from crosserp.connectors.registry import load_connectors
from crosserp.core.models import ColumnMapping
from crosserp.db.repo.users import create_user, get_by_username
from crosserp.db.schema import (
    AppSetting,
    AppUser,
    Base,
    Category,
    EmployeeAdvance,
    HrDepartment,
    ImportBatch,
    KbFolder,
    ModelConfigRecord,
    RawRow,
    Settlement,
    Store,
    TravelRequest,
    UserRole,
    UserSession,
    Voucher,
)
from crosserp.demo.scopes import seed_demo_role_accounts
from crosserp.demo.seed_catalog_inv import (
    seed_brands_and_categories,
    seed_catalog_and_costs,
    seed_warehouses_and_inventory,
)
from crosserp.demo.seed_finance_tax import (
    seed_expenses_and_tax,
    seed_ingest_cleansing_and_fx,
    seed_ledger_and_vouchers,
    seed_recon_and_profit,
)
from crosserp.demo.seed_helpers import sync_all_entity_versions
from crosserp.demo.seed_p5_governance import (
    seed_ads_domain,
    seed_approvals_notify_integration_ai_iam,
    seed_hr_and_payroll,
    seed_office_and_kb,
)
from crosserp.demo.seed_supply_logi_sales import (
    seed_carriers_and_shipments,
    seed_crm_and_sales,
    seed_procurement_and_replenishment,
)
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.profit.service import compute_and_save
from crosserp.recon.engine import reconcile_all

_PROTECTED_SETTING_KEYS = frozenset({"agent_available_models", "agent_ai_mode", "solo_mode"})
_MIGRATION_SEED_TABLES = frozenset(
    {
        "alembic_version",
        "iam_role",
        "iam_role_permission",
        "iam_role_inheritance",
        "notify_rule",
    }
)

_DEMO_DISPLAY_NAMES: dict[str, str] = {
    "demo-owner": "顾明哲 (风控审批总监)",
    "demo-store-operator": "陈凯文 (店铺运营)",
    "demo-advertising": "孙浩然 (广告投放师)",
    "demo-customer-service": "许诺 (海外客服主管)",
    "demo-ops-manager": "林嘉琪 (跨境运营主管)",
    "demo-product": "马思雨 (选品开发师)",
    "demo-purchaser": "周文博 (资深采购经理)",
    "demo-warehouse": "张志强 (全球仓配主管)",
    "demo-accountant": "刘欣怡 (结算对账会计)",
    "demo-finance": "吴佩珊 (财务主管)",
    "demo-cashier": "黄俊杰 (资金出纳)",
    "demo-hr": "苏婉清 (人力资源经理)",
    "demo-employee": "赵子轩 (德国站运营)",
    "demo-dept": "钱雨桐 (独立站主管)",
    "demo-auditor": "审计复核专员",
    "demo-viewer": "外部顾问访客",
}


def _beijing_now(now_utc: datetime) -> datetime:
    try:
        bj_tz: tzinfo = ZoneInfo("Asia/Shanghai")
    except ZoneInfoNotFoundError:
        bj_tz = fixed_timezone(timedelta(hours=8), "Asia/Shanghai")
    return now_utc.astimezone(bj_tz)


def _locate_samples_dir() -> Path:
    packaged = Path(__file__).resolve().parent / "samples"
    if (packaged / "sku_map.csv").is_file():
        return packaged
    repo_samples = Path(__file__).resolve().parents[3] / "samples" / "synthetic"
    if (repo_samples / "sku_map.csv").is_file():
        return repo_samples
    raise FileNotFoundError("未找到合成样本目录 src/crosserp/demo/samples 或 samples/synthetic")


@dataclass(frozen=True)
class _AdminSnapshot:
    id: UUID
    username: str
    display_name: str
    password_hash: str
    is_active: bool
    failed_logins: int
    locked_until: datetime | None
    password_changed_at: datetime
    must_change_password: bool
    created_at: datetime
    permission_version: int
    roles: tuple[tuple[str, UUID | None, datetime], ...]
    sessions: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class _ModelConfigSnapshot:
    id: UUID
    config_key: str
    base_url: str
    model: str
    api_key_ciphertext: str | None
    masked_api_key: str | None
    key_version: str | None
    temperature_text: str | None
    max_tokens: int | None
    revision: int
    last_test_at: datetime | None
    last_test_ok: bool | None
    updated_by: UUID | None
    updated_at: datetime


@dataclass(frozen=True)
class _SettingSnapshot:
    key: str
    value_json: Any
    updated_by: UUID | None
    updated_at: datetime


@dataclass(frozen=True)
class _PreservedState:
    admin: _AdminSnapshot | None
    model_configs: tuple[_ModelConfigSnapshot, ...]
    settings: tuple[_SettingSnapshot, ...]


def _capture_preserved_state(session: Session, now: datetime) -> _PreservedState:
    admin_row = get_by_username(session, "admin")
    admin_snap = cast(_AdminSnapshot | None, None)
    if admin_row is not None:
        role_rows = list(session.scalars(select(UserRole).where(UserRole.user_id == admin_row.id)))
        session_rows = list(
            session.scalars(
                select(UserSession).where(
                    UserSession.user_id == admin_row.id,
                    UserSession.revoked_at.is_(None),
                    UserSession.expires_at > now,
                )
            )
        )
        admin_snap = _AdminSnapshot(
            id=admin_row.id,
            username=admin_row.username,
            display_name=admin_row.display_name,
            password_hash=admin_row.password_hash,
            is_active=admin_row.is_active,
            failed_logins=admin_row.failed_logins,
            locked_until=admin_row.locked_until,
            password_changed_at=admin_row.password_changed_at,
            must_change_password=admin_row.must_change_password,
            created_at=admin_row.created_at,
            permission_version=admin_row.permission_version,
            roles=tuple((r.role, r.granted_by, r.granted_at) for r in role_rows),
            sessions=tuple(
                {
                    "id": s_row.id,
                    "user_id": s_row.user_id,
                    "created_at": s_row.created_at,
                    "expires_at": s_row.expires_at,
                    "last_seen_at": s_row.last_seen_at,
                    "ip": s_row.ip,
                    "user_agent": s_row.user_agent,
                    "csrf_token_hash": s_row.csrf_token_hash,
                    "revoked_at": s_row.revoked_at,
                }
                for s_row in session_rows
            ),
        )

    cfg_rows = list(session.scalars(select(ModelConfigRecord)))
    cfg_snaps = tuple(
        _ModelConfigSnapshot(
            id=c.id,
            config_key=c.config_key,
            base_url=c.base_url,
            model=c.model,
            api_key_ciphertext=c.api_key_ciphertext,
            masked_api_key=c.masked_api_key,
            key_version=c.key_version,
            temperature_text=c.temperature_text,
            max_tokens=c.max_tokens,
            revision=c.revision,
            last_test_at=c.last_test_at,
            last_test_ok=c.last_test_ok,
            updated_by=c.updated_by,
            updated_at=c.updated_at,
        )
        for c in cfg_rows
    )

    setting_rows = list(
        session.scalars(select(AppSetting).where(AppSetting.key.in_(_PROTECTED_SETTING_KEYS)))
    )
    setting_snaps = tuple(
        _SettingSnapshot(
            key=s.key,
            value_json=s.value_json,
            updated_by=s.updated_by,
            updated_at=s.updated_at,
        )
        for s in setting_rows
    )
    return _PreservedState(admin=admin_snap, model_configs=cfg_snaps, settings=setting_snaps)


def _wipe_business_tables(session: Session) -> None:
    session.execute(
        update(Voucher).values(
            reverses_voucher_id=None,
            reversed_by_voucher_id=None,
            replaces_voucher_id=None,
            adjusts_voucher_id=None,
        )
    )
    session.execute(update(Category).values(parent_id=None))
    session.execute(update(KbFolder).values(parent_id=None))
    session.execute(update(HrDepartment).values(parent_id=None))
    session.execute(update(TravelRequest).values(matched_claim_id=None))
    session.execute(update(EmployeeAdvance).values(offset_claim_id=None))
    session.flush()

    for table in reversed(Base.metadata.sorted_tables):
        if table.name in _MIGRATION_SEED_TABLES:
            continue
        if table.name == "warehouse":
            session.execute(delete(table).where(table.c.id != TRANSIT_WAREHOUSE_ID))
            continue
        session.execute(delete(table))
    session.flush()


def _restore_preserved_state(
    session: Session, preserved: _PreservedState, now: datetime
) -> AppUser:
    if preserved.admin is not None:
        snap = preserved.admin
        admin_user = AppUser(
            id=snap.id,
            username=snap.username,
            display_name=snap.display_name,
            password_hash=snap.password_hash,
            is_active=snap.is_active,
            failed_logins=snap.failed_logins,
            locked_until=snap.locked_until,
            password_changed_at=snap.password_changed_at,
            must_change_password=snap.must_change_password,
            created_at=snap.created_at,
            permission_version=snap.permission_version,
        )
        session.add(admin_user)
        session.flush()
        if snap.roles:
            for role_name, granted_by, granted_at in snap.roles:
                session.add(
                    UserRole(
                        user_id=admin_user.id,
                        role=role_name,
                        granted_by=granted_by,
                        granted_at=granted_at,
                    )
                )
        else:
            for role in Role:
                session.add(
                    UserRole(
                        user_id=admin_user.id,
                        role=role.value,
                        granted_by=admin_user.id,
                        granted_at=now,
                    )
                )
        for sess_item in snap.sessions:
            session.add(UserSession(**sess_item))
    else:
        admin_user = create_user(
            session,
            username="admin",
            password="CrossERP-2026!",
            display_name="陈思远 (系统管理员)",
            roles=tuple(Role),
        )
        admin_user.password_hash = hash_password("CrossERP-2026!")

    for cfg in preserved.model_configs:
        session.add(
            ModelConfigRecord(
                id=cfg.id,
                config_key=cfg.config_key,
                base_url=cfg.base_url,
                model=cfg.model,
                api_key_ciphertext=cfg.api_key_ciphertext,
                masked_api_key=cfg.masked_api_key,
                key_version=cfg.key_version,
                temperature_text=cfg.temperature_text,
                max_tokens=cfg.max_tokens,
                revision=cfg.revision,
                last_test_at=cfg.last_test_at,
                last_test_ok=cfg.last_test_ok,
                updated_by=admin_user.id,
                updated_at=cfg.updated_at,
            )
        )

    restored_keys: set[str] = set()
    for st in preserved.settings:
        restored_keys.add(st.key)
        session.add(
            AppSetting(
                key=st.key,
                value_json=st.value_json,
                updated_by=st.updated_by,
                updated_at=st.updated_at,
            )
        )
    if "solo_mode" not in restored_keys:
        session.add(AppSetting(key="solo_mode", value_json=True, updated_by=None, updated_at=now))
    if "agent_ai_mode" not in restored_keys:
        session.add(
            AppSetting(key="agent_ai_mode", value_json="normal", updated_by=None, updated_at=now)
        )
    session.flush()
    return admin_user


def _run_synthetic_sample_pipeline(session: Session) -> dict[str, int]:
    samples_dir = _locate_samples_dir()
    pkg_maps = mappings_dir()
    connectors = load_connectors()
    by_id = {conn.id: conn for conn in connectors}

    jobs: list[tuple[Path, str, Path | None, str | None, str | None]] = [
        (samples_dir / "sku_map.csv", "generic.mapped", pkg_maps / "template_sku.yaml", None, None),
        (samples_dir / "costs.csv", "generic.mapped", pkg_maps / "template_costs.yaml", None, None),
        (
            samples_dir / "fee_reference.csv",
            "generic.mapped",
            pkg_maps / "template_fee_reference.yaml",
            None,
            None,
        ),
        (
            samples_dir / "fx_rates.csv",
            "generic.mapped",
            pkg_maps / "template_fx_rates.yaml",
            None,
            None,
        ),
        (
            samples_dir / "orders.csv",
            "generic.mapped",
            samples_dir / "mappings" / "synthetic_orders.yaml",
            None,
            None,
        ),
        (
            samples_dir / "amazon_de_2026-10-01_2026-10-14.tsv",
            "amazon.settlement_v2",
            None,
            None,
            None,
        ),
        (
            samples_dir / "amazon_us_2026-10-01_2026-10-14.tsv",
            "amazon.settlement_v2",
            None,
            None,
            None,
        ),
        (samples_dir / "amazon_us_unbalanced.tsv", "amazon.settlement_v2", None, None, None),
        (
            samples_dir / "shopify_payout_2026-10-07.csv",
            "shopify.payouts",
            None,
            "USD",
            "shopify-main",
        ),
        (
            samples_dir / "shopify_payout_2026-10-21.csv",
            "shopify.payouts",
            None,
            "USD",
            "shopify-main",
        ),
    ]

    imported_batches = 0
    for file_path, conn_id, mapping_path, currency, store in jobs:
        connector = type(by_id[conn_id])()
        if currency is not None or store is not None:
            defaults: dict[str, Any] = {}
            if currency is not None:
                defaults["currency"] = currency.strip().upper()
            if store is not None:
                defaults["store_name"] = store.strip()
            override_map = ColumnMapping(defaults=defaults)
            import_file(session, file_path, connector, override_map)
        else:
            loaded_map = None if mapping_path is None else load_mapping(mapping_path)
            import_file(session, file_path, connector, loaded_map)
        imported_batches += 1

    recon_results = reconcile_all(session, "2026-10")
    profit_count = 0
    for recon_item in recon_results:
        compute_and_save(session, recon_item.store_id, "2026-10")
        profit_count += 1
    session.flush()
    return {
        "importedBatches": imported_batches,
        "reconStores": len(recon_results),
        "profitStores": profit_count,
    }


def _enrich_demo_users_and_aliases(session: Session, *, admin_id: UUID) -> dict[str, UUID]:
    all_users = list(session.scalars(select(AppUser)))
    users_by_name: dict[str, UUID] = {}
    for user in all_users:
        if user.username in _DEMO_DISPLAY_NAMES:
            user.display_name = _DEMO_DISPLAY_NAMES[user.username]
        users_by_name[user.username] = user.id

    alias_pairs = (
        ("ops", "demo-ops-manager"),
        ("buyer", "demo-purchaser"),
        ("finance", "demo-finance"),
        ("warehouse", "demo-warehouse"),
        ("support", "demo-customer-service"),
        ("hr", "demo-hr"),
        ("approver", "demo-owner"),
    )
    for alias, target in alias_pairs:
        users_by_name[alias] = users_by_name[target]
    users_by_name["admin"] = admin_id
    session.flush()
    return users_by_name


def _cleanup_runtime_agent_storage() -> None:
    """清理演示模式下的运行时智能体会话缓存目录 (不依赖可选运行时包)。"""
    import os

    if importlib.util.find_spec("deerflow") is not None:
        cp_mod = importlib.import_module("deerflow.runtime.checkpointer")
        cp_mod.reset_checkpointer()
    env_home = os.environ.get("CROSSERP_DEERFLOW_HOME")
    if env_home is not None and env_home.strip():
        home = Path(env_home.strip()).expanduser().resolve()
    else:
        home = (load_settings(file_storage_dir=None).file_storage_dir / "deerflow").resolve()
    cp_path = home / "checkpoints.db"
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{cp_path}{suffix}")
        if candidate.is_file():
            candidate.unlink(missing_ok=True)
    for dir_name in ("threads", "users"):
        sub_dir = home / dir_name
        if sub_dir.is_dir():
            shutil.rmtree(sub_dir, ignore_errors=True)


def force_reset_demo_dataset(engine: Engine, database_url: str) -> dict[str, int]:
    """每次启动强制清空业务数据并播种全套确定性模拟数据，同时无损保留 AI 配置与 admin 登录态。"""
    _ = database_url
    now = datetime.now(UTC)
    current_period = _beijing_now(now).strftime("%Y-%m")
    _cleanup_runtime_agent_storage()

    with Session(engine) as session, session.begin():
        preserved = _capture_preserved_state(session, now)
        _wipe_business_tables(session)
        admin_user = _restore_preserved_state(session, preserved, now)
        sample_stats = _run_synthetic_sample_pipeline(session)
        seed_demo_role_accounts(session, granted_by=admin_user.id)
        users_by_name = _enrich_demo_users_and_aliases(session, admin_id=admin_user.id)

        stores_by_name = {s.name: s for s in session.scalars(select(Store))}
        brands, categories = seed_brands_and_categories(session, now)
        sku_by_code = seed_catalog_and_costs(
            session,
            brands=brands,
            categories=categories,
            stores_by_name=stores_by_name,
            now=now,
            current_period=current_period,
        )
        warehouses = seed_warehouses_and_inventory(
            session, admin_id=admin_user.id, sku_by_code=sku_by_code, now=now
        )
        proc_res = seed_procurement_and_replenishment(
            session,
            admin_id=admin_user.id,
            warehouses=warehouses,
            sku_by_code=sku_by_code,
            now=now,
            current_period=current_period,
        )
        logi_res = seed_carriers_and_shipments(session, warehouses=warehouses, now=now)
        crm_res = seed_crm_and_sales(
            session,
            admin_id=admin_user.id,
            stores_by_name=stores_by_name,
            warehouses=warehouses,
            shipments=logi_res["shipments"],
            sku_by_code=sku_by_code,
            now=now,
        )

        batches = list(session.scalars(select(ImportBatch)))
        raw_rows = list(session.scalars(select(RawRow).limit(32)))
        settlements = list(session.scalars(select(Settlement)))

        seed_ingest_cleansing_and_fx(
            session,
            admin_id=admin_user.id,
            batches=batches,
            raw_rows=raw_rows,
            settlements=settlements,
            now=now,
        )
        seed_recon_and_profit(
            session,
            stores_by_name=stores_by_name,
            sku_by_code=sku_by_code,
            now=now,
            current_period=current_period,
        )
        ledger_res = seed_ledger_and_vouchers(
            session,
            admin_id=admin_user.id,
            stores_by_name=stores_by_name,
            settlements=settlements,
            warehouses=warehouses,
            shipments=logi_res["shipments"],
            now=now,
            current_period=current_period,
        )
        exp_res = seed_expenses_and_tax(
            session,
            admin_id=admin_user.id,
            users_by_name=users_by_name,
            stores_by_name=stores_by_name,
            settlements=settlements,
            vouchers=ledger_res["vouchers"],
            orders=list(crm_res["orders"].values()),
            purchase_orders=proc_res["purchaseOrders"],
            now=now,
            current_period=current_period,
        )

        seed_ads_domain(
            session,
            admin_id=admin_user.id,
            stores_by_name=stores_by_name,
            batches=batches,
            sku_by_code=sku_by_code,
            now=now,
            current_period=current_period,
        )
        hr_res = seed_hr_and_payroll(
            session,
            admin_id=admin_user.id,
            users_by_name=users_by_name,
            vouchers=ledger_res["vouchers"],
            now=now,
            current_period=current_period,
        )
        seed_office_and_kb(
            session,
            admin_id=admin_user.id,
            users_by_name=users_by_name,
            employees=hr_res["employees"],
            warehouses=warehouses,
            sku_by_code=sku_by_code,
            now=now,
            current_period=current_period,
        )
        seed_approvals_notify_integration_ai_iam(
            session,
            admin_id=admin_user.id,
            users_by_name=users_by_name,
            stores_by_name=stores_by_name,
            batches=batches,
            vouchers=ledger_res["vouchers"],
            purchase_orders=proc_res["purchaseOrders"],
            expense_claims=exp_res["expenseClaims"],
            now=now,
            current_period=current_period,
        )

        synced_entities = sync_all_entity_versions(session, now=now, actor_id=admin_user.id)
        append_audit(
            session,
            "system",
            "demo.force_reset",
            "system",
            "realistic_demo_dataset",
            None,
            {
                "period": current_period,
                "stores": len(stores_by_name),
                "importedBatches": sample_stats["importedBatches"],
                "skusTotal": len(sku_by_code),
                "syncedEntityVersions": synced_entities,
            },
            reason="启动强制重置全套企业级真实模拟数据",
        )
        session.flush()

    return {
        "stores": len(stores_by_name),
        "importedBatches": sample_stats["importedBatches"],
        "reconStores": sample_stats["reconStores"],
        "profitStores": sample_stats["profitStores"],
        "skusTotal": len(sku_by_code),
        "orderExceptions": 12,
    }


__all__ = ["force_reset_demo_dataset"]
