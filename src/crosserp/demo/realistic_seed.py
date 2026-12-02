"""CrossERP 强制模拟数据重置与全业务域高逼真演示播种引擎。"""

# 中文演示业务文本与说明使用全角标点。
# ruff: noqa: RUF001, RUF002

from __future__ import annotations

import importlib
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from datetime import timezone as fixed_timezone
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any, cast
from uuid import NAMESPACE_DNS, UUID, uuid5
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
    AdCampaign,
    AgentSuggestion,
    Approval,
    AppSetting,
    AppUser,
    Base,
    Brand,
    Carrier,
    Category,
    CrmContact,
    CrmCustomer,
    InventoryAlert,
    KbFolder,
    KbPage,
    KbQaPair,
    KbSpace,
    Listing,
    ModelConfigRecord,
    OrderException,
    ProfitSnapshot,
    PurchaseOrder,
    PurchaseOrderLine,
    ReconRun,
    SalesOrder,
    SalesOrderLine,
    Shipment,
    ShipmentLine,
    Sku,
    SkuCost,
    StockBalance,
    Store,
    Supplier,
    UserRole,
    UserSession,
    Voucher,
    VoucherLine,
    Warehouse,
)
from crosserp.demo.scopes import seed_demo_role_accounts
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


def _demo_uuid(key: str) -> UUID:
    return uuid5(NAMESPACE_DNS, f"crosserp.demo.{key}")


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
            display_name="管理员",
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


def _seed_brands_and_categories(
    session: Session, now: datetime
) -> tuple[dict[str, Brand], dict[str, Category]]:
    brand_defs = (
        ("aerosip", "AeroSip 极简饮具"),
        ("nordichome", "NordicHome 北欧家居"),
        ("urbantrail", "UrbanTrail 城市户外"),
        ("voltedge", "VoltEdge 数码配件"),
    )
    brands: dict[str, Brand] = {}
    for slug, name in brand_defs:
        brand_row = Brand(
            id=_demo_uuid(f"brand.{slug}"),
            name=name,
            active=True,
            version=1,
            created_at=now - timedelta(days=30),
            updated_at=now - timedelta(days=2),
            provenance={"actorType": "system", "source": "realistic_seed"},
        )
        session.add(brand_row)
        brands[slug] = brand_row

    cat_defs = (
        ("drinkware", "保温杯壶"),
        ("stationery", "商务文具"),
        ("bags", "通勤收纳"),
        ("outdoor", "运动水具"),
        ("apparel", "基础服饰"),
        ("electronics", "数码充电配件"),
    )
    categories: dict[str, Category] = {}
    for slug, name in cat_defs:
        cat_row = Category(
            id=_demo_uuid(f"category.{slug}"),
            name=name,
            parent_id=None,
            active=True,
            version=1,
            created_at=now - timedelta(days=30),
            updated_at=now - timedelta(days=2),
        )
        session.add(cat_row)
        categories[slug] = cat_row
    session.flush()
    return brands, categories


def _seed_catalog_and_costs(
    session: Session,
    *,
    brands: dict[str, Brand],
    categories: dict[str, Category],
    stores_by_name: dict[str, Store],
    now: datetime,
    current_period: str,
) -> None:
    store_us = stores_by_name["amazon-us"]
    store_de = stores_by_name["amazon-de"]
    store_sh = stores_by_name["shopify-main"]

    existing_skus = {s.internal_sku: s for s in session.scalars(select(Sku))}
    enrich_map = {
        "INT-CUP-500": (
            "AeroSip Insulated Tumbler 500ml",
            "aerosip",
            "drinkware",
            "USD",
            Decimal("29.9000"),
            Decimal("0.340"),
            "96170010",
        ),
        "INT-MUG-300": (
            "AeroSip Ceramic Travel Mug 300ml",
            "aerosip",
            "drinkware",
            "USD",
            Decimal("24.5000"),
            Decimal("0.280"),
            "96170010",
        ),
        "INT-BAG-01": (
            "UrbanTrail Commute Organizer",
            "urbantrail",
            "bags",
            "USD",
            Decimal("34.9000"),
            Decimal("0.420"),
            "42029200",
        ),
        "INT-BOT-750": (
            "UrbanTrail Tritan Sport Bottle 750ml",
            "urbantrail",
            "outdoor",
            "EUR",
            Decimal("22.9000"),
            Decimal("0.240"),
            "39241000",
        ),
        "INT-PAD-A5": (
            "NordicHome Hardcover Notebook A5",
            "nordichome",
            "stationery",
            "EUR",
            Decimal("18.5000"),
            Decimal("0.310"),
            "48201000",
        ),
        "INT-TEE-M": (
            "NordicHome Heavyweight Tee White M",
            "nordichome",
            "apparel",
            "USD",
            Decimal("28.0000"),
            Decimal("0.220"),
            "61091000",
        ),
        "INT-COST-GAP": (
            "Pilot Sample Kit (Missing Cost)",
            "nordichome",
            "stationery",
            "USD",
            Decimal("19.0000"),
            Decimal("0.180"),
            "48201000",
        ),
    }

    for sku_code, info in enrich_map.items():
        if sku_code not in existing_skus:
            continue
        title_en, brand_key, cat_key, curr, list_price, weight_kg, hs_code = info
        row = existing_skus[sku_code]
        row.title_en = title_en
        row.brand_id = brands[brand_key].id
        row.category_id = categories[cat_key].id
        row.uom = "PCS"
        row.weight_kg = weight_kg
        row.hs_code = hs_code
        row.updated_at = now
        if row.store_id is not None:
            session.add(
                Listing(
                    id=_demo_uuid(f"listing.{sku_code}"),
                    store_id=row.store_id,
                    platform_sku=row.platform_sku,
                    asin=f"B0DEMO{row.platform_sku[:4].replace('-', 'X')}",
                    price=list_price,
                    currency=curr,
                    status="active",
                    version=1,
                    created_at=now - timedelta(days=20),
                    updated_at=now,
                    provenance_json={"source": "realistic_seed"},
                )
            )

    new_skus = (
        (
            "INT-EAR-PRO",
            "EAR-US-PRO",
            "降噪蓝牙耳机 Pro 🎧 曜石黑",
            "VoltEdge ANC Earbuds Pro",
            "voltedge",
            "electronics",
            store_us,
            "USD",
            Decimal("79.9000"),
            Decimal("18.5000"),
            Decimal("3.2000"),
            Decimal("0.195"),
            "85183000",
        ),
        (
            "INT-LAMP-02",
            "LAMP-US-02",
            "护眼磁吸屏幕挂灯 💡 无线旋钮版",
            "NordicHome Screen Light Bar Pro",
            "nordichome",
            "electronics",
            store_us,
            "USD",
            Decimal("54.9000"),
            Decimal("12.8000"),
            Decimal("2.9000"),
            Decimal("0.650"),
            "94052100",
        ),
        (
            "INT-THERM-1L",
            "THERM-DE-1L",
            "户外大容量焖烧壶 🍲 1000ml 军绿",
            "UrbanTrail Vacuum Food Jar 1L",
            "urbantrail",
            "outdoor",
            store_de,
            "EUR",
            Decimal("39.9000"),
            Decimal("8.4000"),
            Decimal("2.4000"),
            Decimal("0.580"),
            "96170090",
        ),
        (
            "INT-HUB-7IN1",
            "HUB-US-07",
            "Type-C 七合一铝壳扩展坞 🔌 4K60Hz",
            "VoltEdge 7-in-1 USB-C Hub",
            "voltedge",
            "electronics",
            store_us,
            "USD",
            Decimal("36.9000"),
            Decimal("7.9000"),
            Decimal("1.6000"),
            Decimal("0.140"),
            "85176299",
        ),
        (
            "INT-STAND-AL",
            "STAND-SH-01",
            "铝合金折叠笔记本支架 💻 深空灰",
            "NordicHome Foldable Laptop Stand",
            "nordichome",
            "electronics",
            store_sh,
            "USD",
            Decimal("42.0000"),
            Decimal("9.2000"),
            Decimal("2.1000"),
            Decimal("0.480"),
            "76169990",
        ),
    )

    for (
        internal_sku,
        platform_sku,
        title,
        title_en,
        brand_key,
        cat_key,
        store_row,
        currency,
        list_price,
        unit_cost,
        freight_unit,
        weight_kg,
        hs_code,
    ) in new_skus:
        sku_row = Sku(
            id=_demo_uuid(f"sku.{internal_sku}"),
            store_id=store_row.id,
            platform_sku=platform_sku,
            internal_sku=internal_sku,
            title=title,
            title_en=title_en,
            brand_id=brands[brand_key].id,
            category_id=categories[cat_key].id,
            uom="PCS",
            weight_kg=weight_kg,
            hs_code=hs_code,
            aliases_json=[platform_sku, internal_sku],
            source_refs_json=[],
            active=True,
            created_at=now - timedelta(days=15),
            updated_at=now - timedelta(days=1),
        )
        session.add(sku_row)
        session.add(
            Listing(
                id=_demo_uuid(f"listing.{internal_sku}"),
                store_id=store_row.id,
                platform_sku=platform_sku,
                asin=f"B0{internal_sku.replace('-', '')[:8]}",
                price=list_price,
                currency=currency,
                status="active",
                version=1,
                created_at=now - timedelta(days=15),
                updated_at=now - timedelta(days=1),
                provenance_json={"source": "realistic_seed"},
            )
        )
        session.add(
            SkuCost(
                id=_demo_uuid(f"cost.{internal_sku}.{current_period}"),
                internal_sku=internal_sku,
                valid_from=now - timedelta(days=60),
                valid_to=None,
                unit_cost=unit_cost,
                currency="USD",
                freight_per_unit=freight_unit,
                source_batch_id=None,
                period=current_period,
                source="purchase",
                status="effective",
                version=1,
                created_at=now - timedelta(days=15),
                updated_at=now - timedelta(days=1),
                provenance_json={"source": "realistic_seed"},
            )
        )
    session.flush()


def _seed_warehouses_and_inventory(session: Session, now: datetime) -> dict[str, Warehouse]:
    wh_defs = (
        ("sz", "深圳坂田中心备货仓", "domestic", "CN", "陈伟"),
        ("nb", "宁波北仑出口集散仓", "domestic", "CN", "林雪"),
        ("fba_ont8", "Amazon FBA 美西 ONT8 仓", "FBA", "US", "Amazon US"),
        ("fba_fra3", "Amazon FBA 德国 FRA3 仓", "FBA", "DE", "Amazon DE"),
        ("la_os", "洛杉矶自营海外仓", "overseas", "US", "Michael Lin"),
    )
    warehouses: dict[str, Warehouse] = {}
    for key, name, kind, country, owner in wh_defs:
        row = Warehouse(
            id=_demo_uuid(f"warehouse.{key}"),
            name=name,
            kind=kind,
            country=country,
            owner=owner,
            status="active",
            version=1,
            created_by=None,
            created_at=now - timedelta(days=45),
            updated_at=now - timedelta(days=1),
        )
        session.add(row)
        warehouses[key] = row
    session.flush()

    stock_defs = (
        ("sz", "INT-CUP-500", "LOT-202610-A", 860, 120, Decimal("32680.0000"), "38.0000"),
        ("fba_ont8", "INT-CUP-500", "LOT-202610-A", 145, 32, Decimal("7685.0000"), "53.0000"),
        ("la_os", "INT-CUP-500", "LOT-202610-B", 310, 20, Decimal("15810.0000"), "51.0000"),
        ("sz", "INT-MUG-300", "LOT-202610-M", 640, 45, Decimal("19840.0000"), "31.0000"),
        ("fba_ont8", "INT-MUG-300", "LOT-202610-M", 290, 24, Decimal("13050.0000"), "45.0000"),
        ("nb", "INT-BAG-01", "LOT-202610-BG", 520, 40, Decimal("22880.0000"), "44.0000"),
        ("fba_ont8", "INT-BAG-01", "LOT-202610-BG", 265, 18, Decimal("15635.0000"), "59.0000"),
        ("fba_fra3", "INT-BOT-750", "LOT-202610-DE", 380, 25, Decimal("12920.0000"), "34.0000"),
        ("fba_fra3", "INT-PAD-A5", "LOT-202610-PD", 740, 10, Decimal("16280.0000"), "22.0000"),
        ("la_os", "INT-TEE-M", "LOT-202610-TE", 430, 35, Decimal("18060.0000"), "42.0000"),
        ("sz", "INT-EAR-PRO", "LOT-202611-EA", 220, 60, Decimal("29040.0000"), "132.0000"),
        ("fba_ont8", "INT-EAR-PRO", "LOT-202611-EA", 580, 75, Decimal("90480.0000"), "156.0000"),
        ("sz", "INT-LAMP-02", "LOT-202611-LM", 410, 30, Decimal("37720.0000"), "92.0000"),
        ("fba_ont8", "INT-LAMP-02", "LOT-202611-LM", 340, 28, Decimal("38420.0000"), "113.0000"),
        ("nb", "INT-THERM-1L", "LOT-202611-TH", 490, 22, Decimal("29400.0000"), "60.0000"),
        ("fba_fra3", "INT-THERM-1L", "LOT-202611-TH", 275, 15, Decimal("21450.0000"), "78.0000"),
        ("sz", "INT-HUB-7IN1", "LOT-202611-HB", 680, 55, Decimal("38760.0000"), "57.0000"),
        ("la_os", "INT-STAND-AL", "LOT-202611-ST", 390, 18, Decimal("25740.0000"), "66.0000"),
    )

    for wh_key, sku_code, batch_key, on_hand, reserved, amount_cny, unit_cost in stock_defs:
        session.add(
            StockBalance(
                id=_demo_uuid(f"stock.{wh_key}.{sku_code}.{batch_key}"),
                warehouse_id=warehouses[wh_key].id,
                internal_sku=sku_code,
                batch_id=None,
                batch_key=batch_key,
                on_hand=on_hand,
                reserved=reserved,
                balance_amount_minor=amount_cny,
                currency="CNY",
                moving_avg_unit_cost=unit_cost,
                is_sellable=True,
                version=1,
                updated_at=now,
            )
        )

    alert_defs = (
        ("fba_ont8", "INT-CUP-500", "LOT-202610-A", "low_stock", 145, 220),
        ("sz", "INT-EAR-PRO", "LOT-202611-EA", "low_stock", 220, 300),
        ("fba_fra3", "INT-PAD-A5", "LOT-202610-PD", "slow_moving", 740, 200),
    )
    for wh_key, sku_code, batch_key, kind, curr_qty, threshold_qty in alert_defs:
        session.add(
            InventoryAlert(
                id=_demo_uuid(f"alert.{wh_key}.{sku_code}.{kind}"),
                warehouse_id=warehouses[wh_key].id,
                internal_sku=sku_code,
                batch_id=None,
                batch_key=batch_key,
                kind=kind,
                status="open",
                current_qty=curr_qty,
                threshold_qty=threshold_qty,
                expires_at=None,
                acked_by=None,
                acked_at=None,
                version=1,
                created_at=now - timedelta(hours=18),
                updated_at=now - timedelta(hours=6),
            )
        )
    session.flush()
    return warehouses


def _seed_orders_exceptions_and_current_profit(
    session: Session,
    *,
    stores_by_name: dict[str, Store],
    warehouses: dict[str, Warehouse],
    now: datetime,
    current_period: str,
) -> None:
    store_us = stores_by_name["amazon-us"]
    store_de = stores_by_name["amazon-de"]
    store_sh = stores_by_name["shopify-main"]

    order_specs: tuple[tuple[Any, ...], ...] = (
        (
            "SO-US-2026-9901",
            store_us,
            "fba_ont8",
            "pending",
            "FBA",
            "USD",
            Decimal("0.0000"),
            "Liam Carter",
            "liam.carter@example.com",
            1,
            "INT-CUP-500",
            "保温杯 🍵 黑色 500ml",
            4,
            Decimal("29.9000"),
            "ADDRESS_INVALID",
            ["需人工核对街道门牌"],
            "收件人美国加州地址缺少公寓单元号，承运商暂挂起派送",
        ),
        (
            "SO-US-2026-9902",
            store_us,
            "fba_ont8",
            "partially_refunded",
            "FBA",
            "USD",
            Decimal("20.0000"),
            "Sophia Bennett",
            "sophia.b@example.com",
            2,
            "INT-EAR-PRO",
            "降噪蓝牙耳机 Pro 🎧 曜石黑",
            1,
            Decimal("79.9000"),
            "HIGH_REFUND_RISK",
            ["部分赔付", "高客单待复核"],
            "买家反馈充电盒指示灯异常申请部分补偿，需运营复核",
        ),
        (
            "SO-DE-2026-8801",
            store_de,
            "fba_fra3",
            "shipped",
            "FBA",
            "EUR",
            Decimal("0.0000"),
            "Lukas Weber",
            "lukas.weber@example.de",
            3,
            "INT-BOT-750",
            "水瓶 💧 透明 750ml",
            3,
            Decimal("22.9000"),
            "CARRIER_DELAY",
            ["清关延迟"],
            "法兰克福海关例行查验滞留超 72 小时，尚未更新妥投",
        ),
        (
            "SO-SH-2026-7701",
            store_sh,
            "la_os",
            "pending",
            "Merchant",
            "USD",
            Decimal("0.0000"),
            "Noah Brooks",
            "noah.brooks@example.com",
            4,
            "INT-TEE-M",
            "短袖 👕 白色 M",
            5,
            Decimal("28.0000"),
            "STOCK_SHORTAGE",
            ["指定仓待调拨"],
            "独立站急单需从洛杉矶仓优先锁定 5 件库存发运",
        ),
        (
            "SO-US-2026-9903",
            store_us,
            "fba_ont8",
            "shipped",
            "FBA",
            "USD",
            Decimal("0.0000"),
            "Olivia Reed",
            "olivia.reed@example.com",
            1,
            "INT-CUP-500",
            "保温杯 🍵 黑色 500ml",
            6,
            Decimal("29.9000"),
            None,
            [],
            None,
        ),
        (
            "SO-US-2026-9904",
            store_us,
            "fba_ont8",
            "shipped",
            "FBA",
            "USD",
            Decimal("0.0000"),
            "Ethan Ward",
            "ethan.ward@example.com",
            2,
            "INT-MUG-300",
            "马克杯 ☕ 白色 300ml",
            4,
            Decimal("24.5000"),
            None,
            [],
            None,
        ),
        (
            "SO-US-2026-9905",
            store_us,
            "fba_ont8",
            "shipped",
            "FBA",
            "USD",
            Decimal("0.0000"),
            "Ava Foster",
            "ava.foster@example.com",
            2,
            "INT-BAG-01",
            "收纳袋 👜 灰色",
            3,
            Decimal("34.9000"),
            None,
            [],
            None,
        ),
        (
            "SO-US-2026-9906",
            store_us,
            "fba_ont8",
            "shipped",
            "FBA",
            "USD",
            Decimal("0.0000"),
            "Mason Hayes",
            "mason.hayes@example.com",
            3,
            "INT-LAMP-02",
            "护眼磁吸屏幕挂灯 💡 无线旋钮版",
            2,
            Decimal("54.9000"),
            None,
            [],
            None,
        ),
        (
            "SO-US-2026-9907",
            store_us,
            "fba_ont8",
            "shipped",
            "FBA",
            "USD",
            Decimal("0.0000"),
            "Chloe Myers",
            "chloe.myers@example.com",
            4,
            "INT-HUB-7IN1",
            "Type-C 七合一铝壳扩展坞 🔌 4K60Hz",
            5,
            Decimal("36.9000"),
            None,
            [],
            None,
        ),
        (
            "SO-DE-2026-8802",
            store_de,
            "fba_fra3",
            "shipped",
            "FBA",
            "EUR",
            Decimal("0.0000"),
            "Hannah Klein",
            "hannah.klein@example.de",
            3,
            "INT-THERM-1L",
            "户外大容量焖烧壶 🍲 1000ml 军绿",
            4,
            Decimal("39.9000"),
            None,
            [],
            None,
        ),
        (
            "SO-DE-2026-8803",
            store_de,
            "fba_fra3",
            "shipped",
            "FBA",
            "EUR",
            Decimal("0.0000"),
            "Jonas Becker",
            "jonas.becker@example.de",
            5,
            "INT-PAD-A5",
            "笔记本 📒 A5",
            8,
            Decimal("18.5000"),
            None,
            [],
            None,
        ),
        (
            "SO-SH-2026-7702",
            store_sh,
            "la_os",
            "shipped",
            "Merchant",
            "USD",
            Decimal("0.0000"),
            "Grace Collins",
            "grace.c@example.com",
            2,
            "INT-STAND-AL",
            "铝合金折叠笔记本支架 💻 深空灰",
            4,
            Decimal("42.0000"),
            None,
            [],
            None,
        ),
    )

    for (
        order_no,
        store_row,
        wh_key,
        status,
        fulfillment,
        currency,
        refund_amt,
        buyer_name,
        buyer_email,
        days_ago,
        _internal_sku,
        _sku_title,
        _qty,
        _unit_price,
        _exc_kind,
        _exc_tags,
        _exc_note,
    ) in order_specs:
        ordered_at = now - timedelta(days=days_ago, hours=3)
        shipped_at = (ordered_at + timedelta(hours=14)) if status != "pending" else None
        order_id = _demo_uuid(f"order.{order_no}")
        session.add(
            SalesOrder(
                id=order_id,
                store_id=store_row.id,
                order_no=order_no,
                ordered_at=ordered_at,
                status=status,
                fulfillment=fulfillment,
                warehouse_id=warehouses[wh_key].id,
                tracking_no=f"TRK-{order_no[-6:]}" if shipped_at is not None else None,
                shipped_at=shipped_at,
                refund_amount_minor=refund_amt,
                currency=currency,
                customer_id=None,
                opportunity_id=None,
                shipment_id=None,
                buyer_name=buyer_name,
                buyer_email=buyer_email,
                provenance_json={"source": "realistic_seed"},
                version=1,
                created_at=ordered_at,
                updated_at=now - timedelta(hours=1),
            )
        )
    session.flush()

    for (
        order_no,
        store_row,
        wh_key,
        _status,
        _fulfillment,
        currency,
        _refund_amt,
        _buyer_name,
        _buyer_email,
        days_ago,
        internal_sku,
        sku_title,
        qty,
        unit_price,
        exc_kind,
        exc_tags,
        exc_note,
    ) in order_specs:
        ordered_at = now - timedelta(days=days_ago, hours=3)
        order_id = _demo_uuid(f"order.{order_no}")
        session.add(
            SalesOrderLine(
                id=_demo_uuid(f"orderline.{order_no}.1"),
                order_id=order_id,
                line_no=1,
                internal_sku=internal_sku,
                title=sku_title,
                qty=qty,
                unit_price_amount=unit_price,
                currency=currency,
            )
        )
        if exc_kind is not None:
            session.add(
                OrderException(
                    id=_demo_uuid(f"order_exc.{order_no}"),
                    order_id=order_id,
                    store_id=store_row.id,
                    warehouse_id=warehouses[wh_key].id,
                    kind=exc_kind,
                    status="open",
                    tags_json=list(exc_tags),
                    resolution_note=exc_note,
                    version=1,
                    created_at=ordered_at + timedelta(hours=6),
                    updated_at=now - timedelta(hours=2),
                )
            )
    session.flush()

    current_profits = (
        (
            "INT-CUP-500",
            store_us,
            "USD",
            248,
            4,
            Decimal("7415.2000"),
            Decimal("1364.0000"),
            Decimal("545.6000"),
            Decimal("1980.4000"),
            Decimal("119.6000"),
            Decimal("620.0000"),
            Decimal("2785.6000"),
            Decimal("7.18000000"),
            Decimal("20000.6080"),
        ),
        (
            "INT-EAR-PRO",
            store_us,
            "USD",
            132,
            3,
            Decimal("10546.8000"),
            Decimal("2442.0000"),
            Decimal("422.4000"),
            Decimal("2110.2000"),
            Decimal("239.7000"),
            Decimal("980.0000"),
            Decimal("4352.5000"),
            Decimal("7.18000000"),
            Decimal("31250.9500"),
        ),
        (
            "INT-LAMP-02",
            store_us,
            "USD",
            94,
            1,
            Decimal("5160.6000"),
            Decimal("1203.2000"),
            Decimal("272.6000"),
            Decimal("1140.5000"),
            Decimal("54.9000"),
            Decimal("410.0000"),
            Decimal("2079.4000"),
            Decimal("7.18000000"),
            Decimal("14930.0920"),
        ),
        (
            "INT-BAG-01",
            store_us,
            "USD",
            118,
            2,
            Decimal("4118.2000"),
            Decimal("826.0000"),
            Decimal("247.8000"),
            Decimal("1065.3000"),
            Decimal("69.8000"),
            Decimal("320.0000"),
            Decimal("1589.3000"),
            Decimal("7.18000000"),
            Decimal("11411.1740"),
        ),
        (
            "INT-BOT-750",
            store_de,
            "EUR",
            160,
            2,
            Decimal("3664.0000"),
            Decimal("640.0000"),
            Decimal("288.0000"),
            Decimal("915.2000"),
            Decimal("45.8000"),
            Decimal("260.0000"),
            Decimal("1515.0000"),
            Decimal("7.82000000"),
            Decimal("11847.3000"),
        ),
        (
            "INT-THERM-1L",
            store_de,
            "EUR",
            88,
            1,
            Decimal("3511.2000"),
            Decimal("739.2000"),
            Decimal("211.2000"),
            Decimal("842.0000"),
            Decimal("39.9000"),
            Decimal("245.0000"),
            Decimal("1433.9000"),
            Decimal("7.82000000"),
            Decimal("11213.0980"),
        ),
        (
            "INT-TEE-M",
            store_sh,
            "USD",
            110,
            2,
            Decimal("3860.0000"),
            Decimal("924.0000"),
            Decimal("198.0000"),
            Decimal("212.3000"),
            Decimal("56.0000"),
            Decimal("310.0000"),
            Decimal("2159.7000"),
            Decimal("7.18000000"),
            Decimal("15506.6460"),
        ),
        (
            "INT-MUG-300",
            store_sh,
            "USD",
            76,
            1,
            Decimal("2480.0000"),
            Decimal("592.8000"),
            Decimal("140.4000"),
            Decimal("136.4000"),
            Decimal("24.5000"),
            Decimal("190.0000"),
            Decimal("1395.9000"),
            Decimal("7.18000000"),
            Decimal("10022.5620"),
        ),
        (
            "INT-CUP-500",
            stores_by_name["Amazon.com"],
            "USD",
            142,
            2,
            Decimal("4245.8000"),
            Decimal("781.0000"),
            Decimal("312.4000"),
            Decimal("1134.8000"),
            Decimal("59.8000"),
            Decimal("350.0000"),
            Decimal("1607.8000"),
            Decimal("7.18000000"),
            Decimal("11544.0040"),
        ),
        (
            "INT-PAD-A5",
            stores_by_name["Amazon.de"],
            "EUR",
            98,
            1,
            Decimal("2294.0000"),
            Decimal("441.0000"),
            Decimal("176.4000"),
            Decimal("573.5000"),
            Decimal("18.5000"),
            Decimal("185.0000"),
            Decimal("899.6000"),
            Decimal("7.82000000"),
            Decimal("7034.8720"),
        ),
    )
    for (
        internal_sku,
        store_row,
        currency,
        qty_sold,
        qty_refunded,
        rev,
        cogs,
        freight,
        fees,
        refunds,
        ads,
        profit,
        fx_rate,
        profit_cny,
    ) in current_profits:
        session.add(
            ProfitSnapshot(
                id=_demo_uuid(f"profit.{current_period}.{store_row.name}.{internal_sku}"),
                period=current_period,
                internal_sku=internal_sku,
                store_id=store_row.id,
                revenue=rev,
                fees=fees,
                refunds=refunds,
                cogs=cogs,
                freight=freight,
                ads=ads,
                profit=profit,
                currency=currency,
                calc_version="v1",
                inputs_hash=sha256(
                    f"{current_period}:{store_row.name}:{internal_sku}".encode()
                ).hexdigest(),
                qty_sold=qty_sold,
                qty_refunded=qty_refunded,
                qty_net=qty_sold - qty_refunded,
                promotion=Decimal("0.0000"),
                fx_rate=fx_rate,
                profit_cny=profit_cny,
                ads_included=True,
                status="ok",
                recon_run_id=None,
            )
        )
    recon_metrics = {
        "amazon-us": (128, 127),
        "amazon-de": (96, 95),
        "shopify-main": (84, 83),
        "Amazon.com": (112, 110),
        "Amazon.de": (72, 71),
    }
    as_of_date = _beijing_now(now).date()
    for s_name, st_row in sorted(stores_by_name.items()):
        recon_pair = recon_metrics.get(s_name)
        tot, matched = recon_pair if recon_pair is not None else (80, 79)
        session.add(
            ReconRun(
                id=_demo_uuid(f"recon.{current_period}.{s_name}"),
                store_id=st_row.id,
                period=current_period,
                as_of=as_of_date,
                rule_set_version="v1",
                started_at=now - timedelta(hours=3),
                finished_at=now - timedelta(hours=2),
                status="done",
                groups_total=tot,
                groups_matched=matched,
                non_order_lines=2,
                created_by="system",
            )
        )
    session.flush()


def _seed_procurement_logistics_finance_crm_kb(
    session: Session,
    *,
    admin_user: AppUser,
    stores_by_name: dict[str, Store],
    warehouses: dict[str, Warehouse],
    now: datetime,
    current_period: str,
) -> None:
    store_us = stores_by_name["amazon-us"]
    store_de = stores_by_name["amazon-de"]

    suppliers = (
        ("xingyao", "永康市星耀不锈钢制品厂", "CNY", "91330784MA2DEMO01", "6222021202000112233"),
        (
            "acoustics",
            "东莞市声学智造科技有限公司",
            "CNY",
            "91441900MA5DEMO02",
            "6228480402000556677",
        ),
        (
            "youpin",
            "义乌市优品箱包供应链有限公司",
            "CNY",
            "91330782MA2DEMO03",
            "6217001502000889900",
        ),
    )
    sup_map: dict[str, Supplier] = {}
    for key, name, currency, tax_id, bank in suppliers:
        row = Supplier(
            id=_demo_uuid(f"supplier.{key}"),
            name=name,
            currency=currency,
            status="active",
            tax_id=tax_id,
            bank_account=bank,
            aliases_json=[name[:6]],
            provenance_json={"source": "realistic_seed"},
            version=1,
            created_at=now - timedelta(days=40),
            updated_at=now - timedelta(days=2),
        )
        session.add(row)
        sup_map[key] = row
    session.flush()

    po_defs = (
        (
            "po1",
            "xingyao",
            "sz",
            "approved",
            Decimal("54000.0000"),
            "INT-CUP-500",
            1200,
            0,
            "45.0000",
        ),
        (
            "po2",
            "acoustics",
            "sz",
            "partially_received",
            Decimal("79200.0000"),
            "INT-EAR-PRO",
            600,
            320,
            "132.0000",
        ),
        ("po3", "youpin", "nb", "draft", Decimal("22000.0000"), "INT-BAG-01", 500, 0, "44.0000"),
        (
            "po4",
            "xingyao",
            "nb",
            "received",
            Decimal("36000.0000"),
            "INT-THERM-1L",
            600,
            600,
            "60.0000",
        ),
    )
    for po_key, sup_key, wh_key, status, total_amt, _sku_code, _qty, _rec_qty, _unit_p in po_defs:
        po_id = _demo_uuid(f"po.{po_key}")
        session.add(
            PurchaseOrder(
                id=po_id,
                supplier_id=sup_map[sup_key].id,
                warehouse_id=warehouses[wh_key].id,
                currency="CNY",
                fx_rate=Decimal("1.00000000"),
                status=status,
                total_amount=total_amt,
                base_total_amount=total_amt,
                origin="human",
                from_plan_line_id=None,
                from_rfq_id=None,
                provenance_json={"source": "realistic_seed"},
                version=1,
                created_at=now - timedelta(days=10),
                updated_at=now - timedelta(days=1),
            )
        )
    session.flush()

    for po_key, _sup_key, _wh_key, _status, total_amt, sku_code, qty, rec_qty, unit_p in po_defs:
        po_id = _demo_uuid(f"po.{po_key}")
        session.add(
            PurchaseOrderLine(
                id=_demo_uuid(f"poline.{po_key}.1"),
                po_id=po_id,
                line_no=1,
                internal_sku=sku_code,
                qty=qty,
                received_qty=rec_qty,
                returned_qty=0,
                unit_price=unit_p,
                expected_at=now + timedelta(days=6),
                line_amount=total_amt,
                base_line_amount=total_amt,
            )
        )
    session.flush()

    carrier_sea = Carrier(
        id=_demo_uuid("carrier.matson"),
        name="美森快船物流 (CLX)",
        status="active",
        provenance_json={"source": "realistic_seed"},
        version=1,
        created_at=now - timedelta(days=30),
        updated_at=now,
    )
    carrier_air = Carrier(
        id=_demo_uuid("carrier.sinotrans"),
        name="中外运中欧空派专线",
        status="active",
        provenance_json={"source": "realistic_seed"},
        version=1,
        created_at=now - timedelta(days=30),
        updated_at=now,
    )
    session.add(carrier_sea)
    session.add(carrier_air)
    session.flush()

    ship_defs = (
        ("ship1", carrier_sea, "sz", "fba_ont8", "INT-CUP-500", 500, Decimal("19000.0000"), 5),
        ("ship2", carrier_air, "nb", "fba_fra3", "INT-THERM-1L", 300, Decimal("18000.0000"), 3),
    )
    for (
        ship_key,
        carrier_row,
        orig_key,
        dest_key,
        _sku_code,
        _qty,
        _move_amt,
        eta_days,
    ) in ship_defs:
        ship_id = _demo_uuid(f"shipment.{ship_key}")
        session.add(
            Shipment(
                id=ship_id,
                carrier_id=carrier_row.id,
                origin_warehouse_id=warehouses[orig_key].id,
                destination_warehouse_id=warehouses[dest_key].id,
                status="in_transit",
                eta=(now + timedelta(days=eta_days)).date(),
                last_tracking_at=now - timedelta(hours=5),
                provenance_json={"source": "realistic_seed"},
                version=1,
                created_at=now - timedelta(days=4),
                updated_at=now - timedelta(hours=5),
            )
        )
    session.flush()

    for (
        ship_key,
        _carrier_row,
        _orig_key,
        _dest_key,
        sku_code,
        qty,
        move_amt,
        _eta_days,
    ) in ship_defs:
        ship_id = _demo_uuid(f"shipment.{ship_key}")
        session.add(
            ShipmentLine(
                id=_demo_uuid(f"shipmentline.{ship_key}.1"),
                shipment_id=ship_id,
                line_no=1,
                internal_sku=sku_code,
                qty=qty,
                batch_id=None,
                move_amount_minor=move_amt,
            )
        )
    session.flush()

    v_defs = (
        (
            "VCH-202610-US",
            store_us,
            "2026-10",
            "settlement",
            "SYN-SETTLE-US-20261014",
            "approved",
            "USD",
            Decimal("2680.5000"),
        ),
        (
            "VCH-202610-DE",
            store_de,
            "2026-10",
            "settlement",
            "SYN-SETTLE-DE-20261014",
            "approved",
            "EUR",
            Decimal("1420.0000"),
        ),
        (
            f"VCH-{current_period.replace('-', '')}-PO",
            None,
            current_period,
            "purchase",
            "PO-ESTIMATE-001",
            "draft",
            "CNY",
            Decimal("54000.0000"),
        ),
    )
    for v_no, st_row, period, src_type, src_id, state, currency, amt in v_defs:
        v_id = _demo_uuid(f"voucher.{v_no}")
        session.add(
            Voucher(
                id=v_id,
                voucher_no=v_no,
                store_id=None if st_row is None else st_row.id,
                period=period,
                source_type=src_type,
                source_id=src_id,
                state=state,
                docstatus=1 if state == "approved" else 0,
                origin="human",
                on_behalf_of=None,
                company_id=None,
                currency=currency,
                total_debit=amt,
                total_credit=amt,
                inputs_hash=sha256(f"{v_no}:{amt}".encode()).hexdigest(),
                accounts_hash=sha256(b"kingdee_default").hexdigest(),
                provenance_json={"source": "realistic_seed"},
                created_by="admin",
                created_at=now - timedelta(days=2),
                updated_at=now - timedelta(hours=4),
            )
        )
    session.flush()

    for v_no, _st_row, _period, _src_type, src_id, _state, currency, amt in v_defs:
        v_id = _demo_uuid(f"voucher.{v_no}")
        session.add(
            VoucherLine(
                id=_demo_uuid(f"vline.{v_no}.1"),
                voucher_id=v_id,
                line_no=1,
                account_key="ar_platform",
                account_code="1122",
                account_name="应收账款-跨境平台" if currency != "CNY" else "库存商品-在途/在库",
                debit=amt,
                credit=Decimal("0.0000"),
                summary=f"{v_no} 借方分录",
                source_ref=src_id,
            )
        )
        session.add(
            VoucherLine(
                id=_demo_uuid(f"vline.{v_no}.2"),
                voucher_id=v_id,
                line_no=2,
                account_key="revenue_main",
                account_code="6001" if currency != "CNY" else "2202",
                account_name="主营业务收入" if currency != "CNY" else "应付暂估",
                debit=Decimal("0.0000"),
                credit=amt,
                summary=f"{v_no} 贷方分录",
                source_ref=src_id,
            )
        )
    session.flush()

    sug1_id = _demo_uuid("agent_sug.1")
    app1_id = _demo_uuid("approval.1")
    sug2_id = _demo_uuid("agent_sug.2")
    app2_id = _demo_uuid("approval.2")

    session.add(
        Approval(
            id=app1_id,
            target_type="AgentSuggestion",
            target_id=str(sug1_id),
            state="pending",
            payload_hash=sha256(b"demo-sug-1").hexdigest(),
            requested_by="ops_assistant",
            requested_at=now - timedelta(hours=4),
            version=1,
            approval_type="agent_suggestion",
            risk_tier="high",
            actor_type="agent",
            on_behalf_of=admin_user.id,
            approver_ids=[str(admin_user.id)],
            current_step=0,
            resolution={
                "note": "美西仓保温杯库存低于安全线，申请从深圳仓调拨 200 件补货",
            },
        )
    )
    session.add(
        Approval(
            id=app2_id,
            target_type="PurchaseOrder",
            target_id=str(_demo_uuid("po.po3")),
            state="pending",
            payload_hash=sha256(b"demo-po-3").hexdigest(),
            requested_by="demo-purchaser",
            requested_at=now - timedelta(hours=2),
            version=1,
            approval_type="purchase_order",
            risk_tier="high",
            actor_type="human",
            on_behalf_of=admin_user.id,
            approver_ids=[str(admin_user.id)],
            current_step=0,
            resolution={
                "note": "义乌优品箱包 300 件通勤包采购补货单待负责人审批",
            },
        )
    )
    session.flush()

    session.add(
        AgentSuggestion(
            id=sug1_id,
            agent_run_id=None,
            kind="InventoryTransfer.propose",
            module="inventory",
            autonomy_level="L2",
            confidence="high",
            status="submitted",
            payload_json={
                "title": "建议从深圳仓紧急补货 200 件 INT-CUP-500 至美西 ONT8",
                "summary": "美西 ONT8 当前可用 145 件，低于 220 件安全库存预警阈值。",
                "targetType": "inventory_alert",
                "targetId": str(_demo_uuid("alert.fba_ont8.INT-CUP-500.low_stock")),
            },
            evidence_json=[{"table": "inventory_alert", "internalSku": "INT-CUP-500"}],
            on_behalf_of=admin_user.id,
            approval_id=app1_id,
            undo_id=None,
            undo_deadline=now + timedelta(hours=24),
            version=1,
            created_at=now - timedelta(hours=4),
            updated_at=now - timedelta(hours=4),
        )
    )
    session.add(
        AgentSuggestion(
            id=sug2_id,
            agent_run_id=None,
            kind="OrderException.propose",
            module="orders",
            autonomy_level="L2",
            confidence="medium",
            status="proposed",
            payload_json={
                "title": "订单 SO-US-2026-9901 需联系买家确认公寓单元号后重派",
                "summary": "Amazon 美西站大额订单地址校验挂起，建议发送站内信确认。",
                "targetType": "order_exception",
                "targetId": "SO-US-2026-9901",
            },
            evidence_json=[{"table": "order_exception", "orderNo": "SO-US-2026-9901"}],
            on_behalf_of=admin_user.id,
            approval_id=None,
            undo_id=None,
            undo_deadline=now + timedelta(hours=24),
            version=1,
            created_at=now - timedelta(hours=2),
            updated_at=now - timedelta(hours=2),
        )
    )
    session.flush()

    ad_defs = (
        (
            "AD-US-CUP-SP",
            store_us,
            "amazon",
            "US 保温杯 SP 自动精准组",
            "USD",
            Decimal("620.0000"),
            Decimal("7415.2000"),
            148200,
            3420,
        ),
        (
            "AD-US-EAR-EX",
            store_us,
            "amazon",
            "US 降噪耳机品牌词防御广告",
            "USD",
            Decimal("980.0000"),
            Decimal("10546.8000"),
            215000,
            4890,
        ),
        (
            "AD-US-LAMP-KW",
            store_us,
            "amazon",
            "US 屏幕挂灯护眼词推广组",
            "USD",
            Decimal("410.0000"),
            Decimal("5160.6000"),
            96400,
            1980,
        ),
        (
            "AD-DE-BOT-SP",
            store_de,
            "amazon",
            "DE 户外水瓶德语长尾投放",
            "EUR",
            Decimal("260.0000"),
            Decimal("3664.0000"),
            72300,
            1410,
        ),
    )
    for code, st_row, plat, name, currency, spend, rev, impr, clicks in ad_defs:
        session.add(
            AdCampaign(
                id=_demo_uuid(f"ad.{code}"),
                store_id=st_row.id,
                campaign_code=code,
                name=name,
                platform=plat,
                currency=currency,
                spend_amount=spend,
                sales_revenue_amount=rev,
                impressions=impr,
                clicks=clicks,
                status="active",
                version=1,
                created_by=admin_user.id,
                created_at=now - timedelta(days=14),
                updated_at=now,
                provenance_json={"source": "realistic_seed"},
            )
        )

    crm_defs = (
        (
            "pacific",
            "Pacific Outdoor Retail LLC",
            "enterprise",
            "US",
            "USD",
            "Emma Watson",
            "emma@pacific-outdoor.example.com",
        ),
        (
            "nordic_b2b",
            "Nordic Concept Store GmbH",
            "wholesale",
            "DE",
            "EUR",
            "Felix Brandt",
            "felix@nordic-concept.example.de",
        ),
        (
            "apex_gift",
            "Apex Corporate Gifting Co.",
            "enterprise",
            "US",
            "USD",
            "Daniel Park",
            "dpark@apexgifting.example.com",
        ),
    )
    for key, cname, ckind, country, curr, _contact_name, email in crm_defs:
        cid = _demo_uuid(f"crm.{key}")
        session.add(
            CrmCustomer(
                id=cid,
                name=cname,
                kind=ckind,
                country=country,
                currency=curr,
                owner_user_id=admin_user.id,
                website=f"https://{key}.example.com",
                email=email,
                phone="+1-415-555-0199",
                note="核心出海 B2B 渠道客户",
                tags_json=["重点客户", country],
                status="active",
                version=1,
                created_by=admin_user.id,
                created_at=now - timedelta(days=25),
                updated_at=now - timedelta(days=1),
                provenance_json={"source": "realistic_seed"},
            )
        )
    session.flush()

    for key, _cname, _ckind, _country, _curr, contact_name, email in crm_defs:
        cid = _demo_uuid(f"crm.{key}")
        session.add(
            CrmContact(
                id=_demo_uuid(f"crm_contact.{key}"),
                customer_id=cid,
                name=contact_name,
                title="采购总监",
                phone="+1-415-555-0199",
                email=email,
                is_primary=True,
                version=1,
                created_by=admin_user.id,
                created_at=now - timedelta(days=25),
                updated_at=now - timedelta(days=1),
                provenance_json={"source": "realistic_seed"},
            )
        )
    session.flush()

    space_id = _demo_uuid("kb.space.sop")
    session.add(
        KbSpace(
            id=space_id,
            code="ops-finance-sop",
            name="跨境运营与财务核对 SOP",
            visibility="public",
            sensitivity="normal",
            reviewer_user_ids_json=[str(admin_user.id)],
            acl_json={"viewRoles": ["admin", "operator", "finance", "viewer", "auditor"]},
            members_json=[],
            version=1,
            created_by=admin_user.id,
            created_at=now - timedelta(days=20),
            updated_at=now,
        )
    )
    session.flush()
    kb_pages = (
        (
            "recon-rule-sop",
            "跨境结算对账与未匹配异常判定规则",
            "# 结算对账与异常分类\n\n"
            "- Amazon 按 `(order-id, sku)` 汇总订单、退款与拒付类行。\n"
            "- 常见未匹配原因码：`NOT_IN_ERP`、`REFUND_WITHOUT_ORDER`、"
            "`QTY_MISMATCH`、`AMOUNT_MISMATCH`、`SKU_UNMAPPED`。\n"
            "- 所有 AI 查询与计算均遵循万分位定点整数规则。",
        ),
        (
            "safety-stock-sop",
            "FBA 与海外仓安全库存预警处置流程",
            "# 安全库存预警处置\n\n"
            "1. 当可售库存低于阈值时触发 `low_stock` 预警。\n"
            "2. 优先从深圳坂田仓或宁波集散仓通过快船/空派补货。\n"
            "3. 涉及跨仓调拨或新增采购审批由管理层批准生效。",
        ),
        (
            "order-exception-sop",
            "异常订单分流与客诉补偿核销指引",
            "# 异常订单处置\n\n"
            "- `ADDRESS_INVALID`：暂停面单打印，联系买家补充公寓门牌后重发。\n"
            "- `HIGH_REFUND_RISK`：高客单退款风险需核对物流轨迹再批准部分赔付。",
        ),
        (
            "sku-onboarding-sop",
            "新品 SKU 建档与单位成本生效期规范",
            "# 新品建档规范\n\n"
            "- 所有内部 SKU 必须绑定品牌、类目及平台 SKU 映射关系。\n"
            "- 缺成本 SKU 会在利润计算时生成 `COST_MISSING` 异常提示。",
        ),
    )
    for slug, title, body_md in kb_pages:
        session.add(
            KbPage(
                id=_demo_uuid(f"kb.page.{slug}"),
                space_id=space_id,
                folder_id=None,
                slug=slug,
                title=title,
                status="published",
                current_version_no=1,
                content_md=body_md,
                entity_type=None,
                entity_id=None,
                expires_at=None,
                sources_json=[],
                tags_json=["SOP", "演示知识库"],
                attachments_json=[],
                approval_id=None,
                version=1,
                created_by=admin_user.id,
                created_at=now - timedelta(days=10),
                updated_at=now - timedelta(days=1),
            )
        )
    session.flush()
    qa_defs = (
        (
            "未匹配订单类结算组包含哪些原因码？",
            "包含 `NOT_IN_ERP`、`REFUND_WITHOUT_ORDER`、`QTY_MISMATCH`、"
            "`AMOUNT_MISMATCH` 与 `SKU_UNMAPPED`。",
        ),
        (
            "美西 ONT8 低库存预警如何处理？",
            "检查深圳坂田中心备货仓可用库存后发起跨仓调拨或提交采购单补充头程发运。",
        ),
        (
            "遇到 ADDRESS_INVALID 异常订单如何操作？",
            "先暂停发运并核对买家收件地址公寓门牌信息，确认无误后再取消挂起。",
        ),
    )
    for idx, (q_text, a_md) in enumerate(qa_defs, start=1):
        session.add(
            KbQaPair(
                id=_demo_uuid(f"kb.qa.{idx}"),
                space_id=space_id,
                question=q_text,
                answer_md=a_md,
                page_id=_demo_uuid("kb.page.recon-rule-sop"),
                status="published",
                version=1,
                created_by=admin_user.id,
                created_at=now - timedelta(days=5),
                updated_at=now - timedelta(days=1),
            )
        )
    session.flush()


def _cleanup_runtime_agent_storage() -> None:
    """清理演示模式下的运行时智能体会话缓存目录（不依赖可选运行时包）。"""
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

        stores = list(session.scalars(select(Store)))
        stores_by_name = {s.name: s for s in stores}
        brands, categories = _seed_brands_and_categories(session, now)
        _seed_catalog_and_costs(
            session,
            brands=brands,
            categories=categories,
            stores_by_name=stores_by_name,
            now=now,
            current_period=current_period,
        )
        warehouses = _seed_warehouses_and_inventory(session, now)
        _seed_orders_exceptions_and_current_profit(
            session,
            stores_by_name=stores_by_name,
            warehouses=warehouses,
            now=now,
            current_period=current_period,
        )
        _seed_procurement_logistics_finance_crm_kb(
            session,
            admin_user=admin_user,
            stores_by_name=stores_by_name,
            warehouses=warehouses,
            now=now,
            current_period=current_period,
        )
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
            },
            reason="启动强制重置全套真实模拟数据",
        )
        session.flush()

    return {
        "stores": len(stores_by_name),
        "importedBatches": sample_stats["importedBatches"],
        "reconStores": sample_stats["reconStores"],
        "profitStores": sample_stats["profitStores"],
        "skusTotal": 12,
        "orderExceptions": 4,
    }


__all__ = ["force_reset_demo_dataset"]
