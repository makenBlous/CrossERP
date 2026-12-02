"""目录域（品牌/两级类目/SKU/Listing/映射/成本/组合装）与仓储库存域规模化播种。"""

# 中文演示业务文本与说明使用全角标点。
# ruff: noqa: RUF001, RUF002

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from crosserp.db.schema import (
    Batch,
    Brand,
    Bundle,
    Category,
    InventoryAlert,
    InventoryDoc,
    InventoryDocLine,
    Listing,
    Sku,
    SkuCost,
    SkuMapping,
    StockBalance,
    StockCount,
    StockCountLine,
    StockMovement,
    Store,
    Warehouse,
)
from crosserp.demo.seed_helpers import demo_uuid

# 额外 48 个成体系跨境电商标准 SKU:
# (internal_sku, platform_sku, title, title_en, brand_key, cat_key, store_key,
#  ccy, price, cost, freight, weight_kg, hs_code)
_CATALOG_SKU_SPECS: tuple[tuple[Any, ...], ...] = (
    (
        "INT-CUP-750",
        "CUP-US-750",
        "不锈钢真空运动保温瓶 750ml 钛灰",
        "AeroSip Insulated Flask 750ml",
        "aerosip",
        "drinkware_thermos",
        "amazon-us",
        "USD",
        Decimal("34.9000"),
        Decimal("44.0000"),
        Decimal("7.5000"),
        Decimal("0.410"),
        "96170010",
    ),
    (
        "INT-MUG-SET",
        "MUG-US-SET",
        "双层隔热玻璃咖啡杯两只装",
        "AeroSip Double Wall Espresso Set",
        "brewcraft",
        "drinkware_coffee",
        "amazon-us",
        "USD",
        Decimal("28.5000"),
        Decimal("32.0000"),
        Decimal("6.2000"),
        Decimal("0.380"),
        "70133700",
    ),
    (
        "INT-KETTLE-600",
        "KET-US-600",
        "温控手冲咖啡细口壶 600ml 哑光黑",
        "BrewCraft Gooseneck Kettle 600ml",
        "brewcraft",
        "drinkware_coffee",
        "amazon-us",
        "USD",
        Decimal("68.0000"),
        Decimal("112.0000"),
        Decimal("18.5000"),
        Decimal("0.820"),
        "85167190",
    ),
    (
        "INT-GRIND-PRO",
        "GRD-US-PRO",
        "CNC 不锈钢手摇磨豆机 38mm 磨芯",
        "BrewCraft Manual Coffee Grinder",
        "brewcraft",
        "drinkware_coffee",
        "Amazon.com",
        "USD",
        Decimal("59.9000"),
        Decimal("94.0000"),
        Decimal("14.0000"),
        Decimal("0.620"),
        "82100000",
    ),
    (
        "INT-SCALE-CF",
        "SCL-DE-CF",
        "手冲咖啡精密电子秤 0.1g 带计时",
        "BrewCraft Precision Drip Scale",
        "brewcraft",
        "drinkware_coffee",
        "amazon-de",
        "EUR",
        Decimal("32.9000"),
        Decimal("46.0000"),
        Decimal("8.8000"),
        Decimal("0.360"),
        "84238110",
    ),
    (
        "INT-TEA-P400",
        "TEA-SH-400",
        "高硼硅耐热玻璃茶壶 400ml 配滤网",
        "AeroSip Borosilicate Teapot 400ml",
        "aerosip",
        "drinkware_thermos",
        "shopify-main",
        "USD",
        Decimal("26.9000"),
        Decimal("34.0000"),
        Decimal("6.5000"),
        Decimal("0.440"),
        "70134900",
    ),
    (
        "INT-ICE-MOLD",
        "ICE-US-MLD",
        "食品级硅胶威士忌冰球模具 4格",
        "AeroSip Silicone Ice Sphere Tray",
        "aerosip",
        "drinkware_coffee",
        "Amazon.com",
        "USD",
        Decimal("14.9000"),
        Decimal("14.5000"),
        Decimal("3.2000"),
        Decimal("0.210"),
        "39241000",
    ),
    (
        "INT-DOCK-TB4",
        "DCK-US-TB4",
        "雷电四 11合1 桌面扩展工作站",
        "VoltEdge Thunderbolt 4 Pro Dock",
        "voltedge",
        "elec_dock",
        "amazon-us",
        "USD",
        Decimal("189.0000"),
        Decimal("365.0000"),
        Decimal("34.0000"),
        Decimal("0.780"),
        "84733090",
    ),
    (
        "INT-GAN-100W",
        "GAN-US-100",
        "氮化镓 100W 四口快充充电器",
        "VoltEdge 100W GaN USB-C Charger",
        "voltedge",
        "elec_power",
        "amazon-us",
        "USD",
        Decimal("49.9000"),
        Decimal("86.0000"),
        Decimal("9.5000"),
        Decimal("0.235"),
        "85044099",
    ),
    (
        "INT-GAN-65W",
        "GAN-DE-065",
        "氮化镓 65W 欧规折叠快充头",
        "VoltEdge 65W EU GaN Charger",
        "voltedge",
        "elec_power",
        "amazon-de",
        "EUR",
        Decimal("36.9000"),
        Decimal("58.0000"),
        Decimal("7.8000"),
        Decimal("0.165"),
        "85044099",
    ),
    (
        "INT-PB-20K",
        "PBK-US-20K",
        "100W 双向快充数显移动电源 20000mAh",
        "VoltEdge 20000mAh PD Power Bank",
        "voltedge",
        "elec_power",
        "Amazon.com",
        "USD",
        Decimal("64.9000"),
        Decimal("118.0000"),
        Decimal("16.5000"),
        Decimal("0.430"),
        "85076000",
    ),
    (
        "INT-MAG-PAD",
        "MAG-US-31",
        "三合一折叠磁吸无线充底座",
        "VoltEdge 3-in-1 Qi2 Charging Stand",
        "voltedge",
        "elec_power",
        "amazon-us",
        "USD",
        Decimal("45.9000"),
        Decimal("78.0000"),
        Decimal("9.2000"),
        Decimal("0.260"),
        "85044099",
    ),
    (
        "INT-CABLE-2M",
        "CBL-DE-200",
        "240W 编织 USB-C 快充数据线 2米",
        "VoltEdge 240W Braided USB-C Cable",
        "voltedge",
        "elec_dock",
        "Amazon.de",
        "EUR",
        Decimal("15.9000"),
        Decimal("16.0000"),
        Decimal("3.1000"),
        Decimal("0.095"),
        "85444229",
    ),
    (
        "INT-SSD-ENC",
        "SSD-US-NV2",
        "M.2 NVMe 铝壳散热高速硬盘盒",
        "VoltEdge 10Gbps NVMe Enclosure",
        "voltedge",
        "elec_dock",
        "shopify-main",
        "USD",
        Decimal("29.9000"),
        Decimal("44.0000"),
        Decimal("5.4000"),
        Decimal("0.125"),
        "84733090",
    ),
    (
        "INT-WEBCAM-4K",
        "CAM-US-4K",
        "双麦降噪 4K 自动对焦办公摄像头",
        "LumiDesk 4K AI Studio Webcam",
        "lumidesk",
        "elec_audio",
        "amazon-us",
        "USD",
        Decimal("89.0000"),
        Decimal("168.0000"),
        Decimal("18.0000"),
        Decimal("0.310"),
        "85258919",
    ),
    (
        "INT-MIC-USB",
        "MIC-US-POD",
        "桌面心型指向电容麦克风 RGB 版",
        "LumiDesk Studio USB Condenser Mic",
        "lumidesk",
        "elec_audio",
        "Amazon.com",
        "USD",
        Decimal("58.0000"),
        Decimal("104.0000"),
        Decimal("14.5000"),
        Decimal("0.490"),
        "85181000",
    ),
    (
        "INT-DESK-MAT",
        "MAT-US-XL",
        "美利奴羊毛毡超大桌面办公垫 90x40cm",
        "NordicHome Felt Desk Mat 90x40cm",
        "nordichome",
        "home_desk",
        "shopify-main",
        "USD",
        Decimal("27.9000"),
        Decimal("32.0000"),
        Decimal("7.4000"),
        Decimal("0.520"),
        "56029000",
    ),
    (
        "INT-RISER-WAL",
        "RSR-US-WAL",
        "北美黑胡桃木实木显示器增高架",
        "LumiDesk Solid Walnut Monitor Riser",
        "lumidesk",
        "home_desk",
        "shopify-main",
        "USD",
        Decimal("74.0000"),
        Decimal("128.0000"),
        Decimal("24.0000"),
        Decimal("1.450"),
        "44209090",
    ),
    (
        "INT-ARM-MON",
        "ARM-DE-S1",
        "气弹单屏人体工学显示器悬臂支架",
        "LumiDesk Gas Spring Monitor Arm",
        "lumidesk",
        "home_desk",
        "amazon-de",
        "EUR",
        Decimal("49.9000"),
        Decimal("82.0000"),
        Decimal("21.0000"),
        Decimal("2.180"),
        "83024200",
    ),
    (
        "INT-CABLE-TRY",
        "TRY-DE-UD",
        "免打孔桌面底部钢制理线收纳槽",
        "NordicHome Under Desk Cable Tray",
        "nordichome",
        "home_storage",
        "Amazon.de",
        "EUR",
        Decimal("24.9000"),
        Decimal("34.0000"),
        Decimal("9.6000"),
        Decimal("0.890"),
        "73269090",
    ),
    (
        "INT-KB-MECH75",
        "KBD-US-75",
        "75% 配列三模 Gasket 热插拔机械键盘",
        "LumiDesk 75% Tri-Mode Keyboard",
        "lumidesk",
        "home_desk",
        "amazon-us",
        "USD",
        Decimal("99.0000"),
        Decimal("185.0000"),
        Decimal("26.0000"),
        Decimal("0.980"),
        "84716071",
    ),
    (
        "INT-MOUSE-ERG",
        "MSE-US-ERG",
        "垂直人体工学无线静音鼠标",
        "LumiDesk Ergonomic Vertical Mouse",
        "lumidesk",
        "home_desk",
        "Amazon.com",
        "USD",
        Decimal("34.9000"),
        Decimal("52.0000"),
        Decimal("7.8000"),
        Decimal("0.180"),
        "84716072",
    ),
    (
        "INT-LAMP-CLIP",
        "LMP-DE-CLP",
        "无频闪夹式建筑师护眼台灯",
        "LumiDesk Architect Clamp Lamp",
        "lumidesk",
        "home_desk",
        "amazon-de",
        "EUR",
        Decimal("44.9000"),
        Decimal("74.0000"),
        Decimal("16.2000"),
        Decimal("0.920"),
        "94052100",
    ),
    (
        "INT-BOX-LINEN",
        "BOX-US-3P",
        "可折叠棉麻有盖收纳储物箱三件套",
        "NordicHome Linen Storage Bins 3-Pack",
        "nordichome",
        "home_storage",
        "amazon-us",
        "USD",
        Decimal("31.9000"),
        Decimal("39.0000"),
        Decimal("12.0000"),
        Decimal("1.120"),
        "63079090",
    ),
    (
        "INT-TENT-2P",
        "TNT-US-2P",
        "超轻防风双人三季露营帐篷 210T",
        "PeakCamp Ultralight 2P Tent",
        "peakcamp",
        "out_camp",
        "amazon-us",
        "USD",
        Decimal("139.0000"),
        Decimal("245.0000"),
        Decimal("42.0000"),
        Decimal("2.250"),
        "63062200",
    ),
    (
        "INT-CHAIR-FLD",
        "CHR-US-FLD",
        "7075 航空铝高背便携折叠月亮椅",
        "PeakCamp High-Back Camp Chair",
        "peakcamp",
        "out_camp",
        "Amazon.com",
        "USD",
        Decimal("46.9000"),
        Decimal("76.0000"),
        Decimal("18.0000"),
        Decimal("1.240"),
        "94017900",
    ),
    (
        "INT-LANTERN-LED",
        "LTN-DE-LED",
        "复古充电式无极调光露营氛围灯",
        "PeakCamp Rechargeable Camp Lantern",
        "peakcamp",
        "out_camp",
        "amazon-de",
        "EUR",
        Decimal("29.9000"),
        Decimal("46.0000"),
        Decimal("9.4000"),
        Decimal("0.460"),
        "85131010",
    ),
    (
        "INT-MAT-SLEEP",
        "SLP-DE-INF",
        "R值 4.2 轻量化充气防潮露营睡垫",
        "PeakCamp Insulated Sleeping Pad",
        "peakcamp",
        "out_camp",
        "Amazon.de",
        "EUR",
        Decimal("64.9000"),
        Decimal("110.0000"),
        Decimal("20.0000"),
        Decimal("0.740"),
        "39269090",
    ),
    (
        "INT-POLE-CF",
        "PLE-US-CF2",
        "3K 碳纤维外锁伸缩登山杖一对",
        "PeakCamp Carbon Trekking Poles",
        "peakcamp",
        "out_hike",
        "amazon-us",
        "USD",
        Decimal("54.0000"),
        Decimal("92.0000"),
        Decimal("15.5000"),
        Decimal("0.420"),
        "66020000",
    ),
    (
        "INT-PACK-35L",
        "PK35-DE-NV",
        "防雨罩透气背负 35L 徒步登山背包",
        "UrbanTrail 35L Hiking Backpack",
        "urbantrail",
        "out_hike",
        "amazon-de",
        "EUR",
        Decimal("69.9000"),
        Decimal("115.0000"),
        Decimal("22.5000"),
        Decimal("1.050"),
        "42029200",
    ),
    (
        "INT-STOVE-GAS",
        "STV-US-GAS",
        "3500W 防风便携折叠户外一体炉头",
        "PeakCamp Windproof Camp Stove",
        "peakcamp",
        "out_camp",
        "shopify-main",
        "USD",
        Decimal("28.9000"),
        Decimal("42.0000"),
        Decimal("8.2000"),
        Decimal("0.320"),
        "73211100",
    ),
    (
        "INT-BLANKET-PK",
        "BLN-US-PKT",
        "防水超声波压棉户外野餐垫 200x200cm",
        "PeakCamp Waterproof Picnic Blanket",
        "peakcamp",
        "out_camp",
        "shopify-main",
        "USD",
        Decimal("35.9000"),
        Decimal("48.0000"),
        Decimal("13.5000"),
        Decimal("0.880"),
        "63069090",
    ),
    (
        "INT-SLING-6L",
        "SLG-US-06L",
        "防盗防水通勤单肩斜挎胸包 6L",
        "UrbanTrail Waterproof Crossbody 6L",
        "urbantrail",
        "bag_commute",
        "amazon-us",
        "USD",
        Decimal("42.9000"),
        Decimal("66.0000"),
        Decimal("11.2000"),
        Decimal("0.480"),
        "42029200",
    ),
    (
        "INT-BACKPACK-22L",
        "BPK-US-22L",
        "16寸防震电脑层商务差旅双肩包 22L",
        "UrbanTrail Business Laptop Backpack",
        "urbantrail",
        "bag_commute",
        "amazon-us",
        "USD",
        Decimal("79.0000"),
        Decimal("135.0000"),
        Decimal("24.0000"),
        Decimal("1.120"),
        "42029200",
    ),
    (
        "INT-CUBE-SET6",
        "CUB-DE-06",
        "压缩式旅行衣物分装收纳袋六件套",
        "UrbanTrail Compression Packing Cubes",
        "urbantrail",
        "bag_travel",
        "amazon-de",
        "EUR",
        Decimal("27.9000"),
        Decimal("36.0000"),
        Decimal("8.5000"),
        Decimal("0.420"),
        "42029200",
    ),
    (
        "INT-WASH-BAG",
        "WSH-US-DRY",
        "干湿分离挂钩洗漱收纳包",
        "UrbanTrail Hanging Toiletry Bag",
        "urbantrail",
        "bag_travel",
        "Amazon.com",
        "USD",
        Decimal("23.9000"),
        Decimal("29.0000"),
        Decimal("6.8000"),
        Decimal("0.330"),
        "42029200",
    ),
    (
        "INT-TECH-POUCH",
        "TCH-SH-01",
        "手风琴式数据线数码配件随身包",
        "UrbanTrail Tech Organizer Pouch",
        "urbantrail",
        "bag_commute",
        "shopify-main",
        "USD",
        Decimal("25.9000"),
        Decimal("33.0000"),
        Decimal("6.2000"),
        Decimal("0.280"),
        "42029200",
    ),
    (
        "INT-TAG-RFID",
        "TAG-DE-RF",
        "航空铝防消磁 RFID 行李牌 2只装",
        "UrbanTrail Aluminum Luggage Tag Set",
        "urbantrail",
        "bag_travel",
        "Amazon.de",
        "EUR",
        Decimal("12.9000"),
        Decimal("11.0000"),
        Decimal("2.8000"),
        Decimal("0.110"),
        "76169990",
    ),
    (
        "INT-PET-FEED4L",
        "PET-US-FD4",
        "Wi-Fi 可视化定时定量宠物喂食器 4L",
        "PetNest Smart Pet Feeder 4L",
        "petnest",
        "pet_smart",
        "amazon-us",
        "USD",
        Decimal("89.9000"),
        Decimal("158.0000"),
        Decimal("28.0000"),
        Decimal("1.860"),
        "85098090",
    ),
    (
        "INT-PET-FTN3L",
        "PET-US-WN3",
        "无线水泵不锈钢宠物循环饮水机 3L",
        "PetNest Wireless Pet Water Fountain",
        "petnest",
        "pet_smart",
        "amazon-us",
        "USD",
        Decimal("45.9000"),
        Decimal("74.0000"),
        Decimal("15.0000"),
        Decimal("0.980"),
        "84212110",
    ),
    (
        "INT-PET-BRUSH",
        "PET-DE-BRS",
        "低噪吸剪一体宠物美毛吸毛护理套",
        "PetNest Vacuum Grooming Kit",
        "petnest",
        "pet_care",
        "amazon-de",
        "EUR",
        Decimal("94.9000"),
        Decimal("172.0000"),
        Decimal("32.0000"),
        Decimal("2.350"),
        "85081900",
    ),
    (
        "INT-PET-SEAT",
        "PET-US-CAR",
        "车载防水防抓耐磨宠物安全吊床垫",
        "PetNest Waterproof Dog Car Cover",
        "petnest",
        "pet_care",
        "Amazon.com",
        "USD",
        Decimal("39.9000"),
        Decimal("58.0000"),
        Decimal("14.5000"),
        Decimal("1.350"),
        "63049390",
    ),
    (
        "INT-PET-LEASH",
        "PET-DE-LSH",
        "防爆冲缓冲夜光自动伸缩牵引绳 5m",
        "PetNest Retractable Dog Leash 5m",
        "petnest",
        "pet_care",
        "Amazon.de",
        "EUR",
        Decimal("22.9000"),
        Decimal("28.0000"),
        Decimal("6.2000"),
        Decimal("0.340"),
        "42010000",
    ),
    (
        "INT-PET-TOY3",
        "PET-SH-TY3",
        "自动红外逗猫球与毛毡通道套装",
        "PetNest Interactive Cat Toy Set",
        "petnest",
        "pet_care",
        "shopify-main",
        "USD",
        Decimal("24.9000"),
        Decimal("31.0000"),
        Decimal("6.8000"),
        Decimal("0.390"),
        "95030089",
    ),
    (
        "INT-PEN-PACK4",
        "PEN-DE-04",
        "0.5mm 黄铜质感速干中性签字笔 4支装",
        "NordicHome Brass Gel Pen Set",
        "nordichome",
        "home_stationery",
        "amazon-de",
        "EUR",
        Decimal("16.5000"),
        Decimal("18.0000"),
        Decimal("3.5000"),
        Decimal("0.145"),
        "96081000",
    ),
    (
        "INT-FOLDER-A4",
        "FLD-DE-A4",
        "磁吸 PU 皮革商务 A4 文件夹手册",
        "NordicHome Leather A4 Portfolio",
        "nordichome",
        "home_stationery",
        "Amazon.de",
        "EUR",
        Decimal("31.0000"),
        Decimal("42.0000"),
        Decimal("8.8000"),
        Decimal("0.560"),
        "42021290",
    ),
    (
        "INT-HOODIE-GRY",
        "HDY-SH-GY",
        "420g 重磅有机棉套头连帽卫衣 雾霾灰",
        "NordicHome Heavyweight Hoodie Grey L",
        "nordichome",
        "home_apparel",
        "shopify-main",
        "USD",
        Decimal("58.0000"),
        Decimal("84.0000"),
        Decimal("14.0000"),
        Decimal("0.680"),
        "61102000",
    ),
    (
        "INT-CAP-CORD",
        "CAP-SH-CRD",
        "水洗复古灯芯绒纯棉鸭舌帽 卡其色",
        "UrbanTrail Corduroy Baseball Cap",
        "urbantrail",
        "home_apparel",
        "shopify-main",
        "USD",
        Decimal("22.0000"),
        Decimal("21.0000"),
        Decimal("4.5000"),
        Decimal("0.120"),
        "65050099",
    ),
)


def seed_brands_and_categories(
    session: Session, now: datetime
) -> tuple[dict[str, Brand], dict[str, Category]]:
    """播种 8 大品牌与 18 个两级商品类目树."""
    brand_defs = (
        ("aerosip", "AeroSip 极简饮具"),
        ("nordichome", "NordicHome 北欧家居"),
        ("urbantrail", "UrbanTrail 城市户外"),
        ("voltedge", "VoltEdge 数码配件"),
        ("lumidesk", "LumiDesk 极简办公"),
        ("peakcamp", "PeakCamp 山野露营"),
        ("brewcraft", "BrewCraft 精品咖啡"),
        ("petnest", "PetNest 萌宠智能"),
    )
    brands: dict[str, Brand] = {}
    for slug, name in brand_defs:
        row = Brand(
            id=demo_uuid(f"brand.{slug}"),
            name=name,
            active=True,
            version=1,
            created_at=now - timedelta(days=45),
            updated_at=now - timedelta(days=2),
            provenance={"actorType": "system", "source": "realistic_seed"},
        )
        session.add(row)
        brands[slug] = row
    session.flush()

    parent_cat_defs = (
        ("drinkware", "保温杯壶与饮具"),
        ("electronics", "智能数码与充电"),
        ("outdoor", "户外露营与运动"),
        ("bags", "通勤与差旅箱包"),
        ("home_office", "居家办公与文具"),
        ("pet", "宠物智能与护理"),
    )
    categories: dict[str, Category] = {}
    for slug, name in parent_cat_defs:
        pcat = Category(
            id=demo_uuid(f"category.{slug}"),
            name=name,
            parent_id=None,
            active=True,
            version=1,
            created_at=now - timedelta(days=45),
            updated_at=now - timedelta(days=2),
        )
        session.add(pcat)
        categories[slug] = pcat
    session.flush()

    child_cat_defs = (
        ("drinkware_thermos", "保温瓶与茶具", "drinkware"),
        ("drinkware_coffee", "精品咖啡器具", "drinkware"),
        ("elec_power", "氮化镓快充与电源", "electronics"),
        ("elec_dock", "扩展坞与数据线", "electronics"),
        ("elec_audio", "音频与会议外设", "electronics"),
        ("out_camp", "露营帐篷与装备", "outdoor"),
        ("out_hike", "登山徒步与水具", "outdoor"),
        ("bag_commute", "通勤电脑包", "bags"),
        ("bag_travel", "差旅收纳系列", "bags"),
        ("home_desk", "人体工学桌面架", "home_office"),
        ("home_storage", "家居布艺收纳", "home_office"),
        ("home_stationery", "商务文具礼盒", "home_office"),
        ("home_apparel", "基础针织服饰", "home_office"),
        ("pet_smart", "智能喂水喂食设备", "pet"),
        ("pet_care", "宠物出行与洗护", "pet"),
    )
    for slug, name, parent_slug in child_cat_defs:
        ccat = Category(
            id=demo_uuid(f"category.{slug}"),
            name=name,
            parent_id=categories[parent_slug].id,
            active=True,
            version=1,
            created_at=now - timedelta(days=40),
            updated_at=now - timedelta(days=2),
        )
        session.add(ccat)
        categories[slug] = ccat
    session.flush()
    return brands, categories


def seed_catalog_and_costs(
    session: Session,
    *,
    brands: dict[str, Brand],
    categories: dict[str, Category],
    stores_by_name: dict[str, Store],
    now: datetime,
    current_period: str,
) -> dict[str, Sku]:
    """清洗样本 SKU 标题并播种全系 60 个标准 SKU、Listing、映射、多期成本与组合装."""
    store_us = stores_by_name["amazon-us"]
    store_de = stores_by_name["amazon-de"]
    store_sh = stores_by_name["shopify-main"]

    existing_skus = {s.internal_sku: s for s in session.scalars(select(Sku))}
    # 清洗样本导入 SKU 的生硬 emoji 标题, 并关联正规品牌/类目与基础字段
    sample_enrich_map = {
        "INT-CUP-500": (
            "真空保温杯 黑色 500ml",
            "AeroSip Insulated Tumbler 500ml",
            "aerosip",
            "drinkware_thermos",
            "USD",
            Decimal("29.9000"),
            Decimal("0.340"),
            "96170010",
            Decimal("38.0000"),
            Decimal("5.5000"),
        ),
        "INT-MUG-300": (
            "陶瓷内胆随行马克杯 白色 300ml",
            "AeroSip Ceramic Travel Mug 300ml",
            "aerosip",
            "drinkware_coffee",
            "USD",
            Decimal("24.5000"),
            Decimal("0.280"),
            "96170010",
            Decimal("31.0000"),
            Decimal("4.8000"),
        ),
        "INT-BAG-01": (
            "防泼水通勤多层收纳袋 浅灰",
            "UrbanTrail Commute Organizer",
            "urbantrail",
            "bag_commute",
            "USD",
            Decimal("34.9000"),
            Decimal("0.420"),
            "42029200",
            Decimal("44.0000"),
            Decimal("6.2000"),
        ),
        "INT-BOT-750": (
            "Tritan 户外运动水瓶 透明 750ml",
            "UrbanTrail Tritan Sport Bottle 750ml",
            "urbantrail",
            "out_hike",
            "EUR",
            Decimal("22.9000"),
            Decimal("0.240"),
            "39241000",
            Decimal("34.0000"),
            Decimal("4.9000"),
        ),
        "INT-PAD-A5": (
            "北欧精装点阵商务笔记本 A5",
            "NordicHome Hardcover Notebook A5",
            "nordichome",
            "home_stationery",
            "EUR",
            Decimal("18.5000"),
            Decimal("0.310"),
            "48201000",
            Decimal("22.0000"),
            Decimal("3.8000"),
        ),
        "INT-TEE-M": (
            "重磅纯棉基础短袖 白色 M码",
            "NordicHome Heavyweight Tee White M",
            "nordichome",
            "home_apparel",
            "USD",
            Decimal("28.0000"),
            Decimal("0.220"),
            "61091000",
            Decimal("42.0000"),
            Decimal("5.2000"),
        ),
        "INT-COST-GAP": (
            "待核定新品打样套件",
            "Pilot Sample Kit",
            "nordichome",
            "home_stationery",
            "USD",
            Decimal("19.0000"),
            Decimal("0.180"),
            "48201000",
            Decimal("28.0000"),
            Decimal("4.0000"),
        ),
    }

    for sku_code, info in sample_enrich_map.items():
        if sku_code not in existing_skus:
            continue
        (
            clean_title,
            title_en,
            brand_key,
            cat_key,
            curr,
            list_price,
            weight_kg,
            hs_code,
            cost_cny,
            freight_cny,
        ) = info
        row = existing_skus[sku_code]
        row.title = clean_title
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
                    id=demo_uuid(f"listing.{sku_code}"),
                    store_id=row.store_id,
                    platform_sku=row.platform_sku,
                    asin=f"B0CS{row.platform_sku[:6].replace('-', '')}",
                    price=list_price,
                    currency=curr,
                    status="active",
                    version=1,
                    created_at=now - timedelta(days=30),
                    updated_at=now,
                    provenance_json={"source": "realistic_seed"},
                )
            )
        if sku_code != "INT-COST-GAP":
            session.add(
                SkuCost(
                    id=demo_uuid(f"cost.{sku_code}.{current_period}"),
                    internal_sku=sku_code,
                    valid_from=now - timedelta(days=20),
                    valid_to=None,
                    unit_cost=cost_cny,
                    currency="CNY",
                    freight_per_unit=freight_cny,
                    source_batch_id=None,
                    period=current_period,
                    source="purchase",
                    status="effective",
                    version=1,
                    created_at=now - timedelta(days=20),
                    updated_at=now - timedelta(days=1),
                    provenance_json={"source": "realistic_seed"},
                )
            )

    # 原 5 个核心主推 SKU(彻底去除 emoji) + 48 个全品类企业 SKU = 60 个标准 SKU
    hero_skus: tuple[tuple[Any, ...], ...] = (
        (
            "INT-EAR-PRO",
            "EAR-US-PRO",
            "主动降噪蓝牙耳机 Pro 曜石黑",
            "VoltEdge ANC Earbuds Pro",
            "voltedge",
            "elec_audio",
            "amazon-us",
            "USD",
            Decimal("79.9000"),
            Decimal("132.0000"),
            Decimal("18.5000"),
            Decimal("0.195"),
            "85183000",
        ),
        (
            "INT-LAMP-02",
            "LAMP-US-02",
            "护眼磁吸屏幕挂灯 无线旋钮版",
            "LumiDesk Screen Light Bar Pro",
            "lumidesk",
            "home_desk",
            "amazon-us",
            "USD",
            Decimal("54.9000"),
            Decimal("92.0000"),
            Decimal("14.0000"),
            Decimal("0.650"),
            "94052100",
        ),
        (
            "INT-THERM-1L",
            "THERM-DE-1L",
            "户外大容量焖烧壶 1000ml 军绿",
            "UrbanTrail Vacuum Food Jar 1L",
            "urbantrail",
            "out_hike",
            "amazon-de",
            "EUR",
            Decimal("39.9000"),
            Decimal("60.0000"),
            Decimal("11.2000"),
            Decimal("0.580"),
            "96170090",
        ),
        (
            "INT-HUB-7IN1",
            "HUB-US-07",
            "Type-C 七合一铝壳扩展坞 4K60Hz",
            "VoltEdge 7-in-1 USB-C Hub",
            "voltedge",
            "elec_dock",
            "amazon-us",
            "USD",
            Decimal("36.9000"),
            Decimal("57.0000"),
            Decimal("8.8000"),
            Decimal("0.140"),
            "85176299",
        ),
        (
            "INT-STAND-AL",
            "STAND-SH-01",
            "铝合金折叠笔记本支架 深空灰",
            "LumiDesk Foldable Laptop Stand",
            "lumidesk",
            "home_desk",
            "shopify-main",
            "USD",
            Decimal("42.0000"),
            Decimal("66.0000"),
            Decimal("11.5000"),
            Decimal("0.480"),
            "76169990",
        ),
    )

    all_new_skus = hero_skus + _CATALOG_SKU_SPECS
    sku_by_code: dict[str, Sku] = dict(existing_skus)

    for idx, spec in enumerate(all_new_skus):
        (
            internal_sku,
            platform_sku,
            title,
            title_en,
            brand_key,
            cat_key,
            store_key,
            currency,
            list_price,
            unit_cost,
            freight_unit,
            weight_kg,
            hs_code,
        ) = spec
        store_row = stores_by_name[store_key]
        is_paused_listing = idx % 13 == 11
        sku_row = Sku(
            id=demo_uuid(f"sku.{internal_sku}"),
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
            created_at=now - timedelta(days=25),
            updated_at=now - timedelta(days=1),
        )
        session.add(sku_row)
        sku_by_code[internal_sku] = sku_row

        asin_code = (
            f"B0{internal_sku.replace('-', '')[:8]}"
            if store_row.platform == "amazon"
            else f"SH-{platform_sku}"
        )
        session.add(
            Listing(
                id=demo_uuid(f"listing.{internal_sku}"),
                store_id=store_row.id,
                platform_sku=platform_sku,
                asin=asin_code,
                price=list_price,
                currency=currency,
                status="paused" if is_paused_listing else "active",
                version=1,
                created_at=now - timedelta(days=25),
                updated_at=now - timedelta(days=1),
                provenance_json={"source": "realistic_seed"},
            )
        )
        session.add(
            SkuMapping(
                id=demo_uuid(f"skumap.{internal_sku}"),
                platform_sku=platform_sku,
                store_id=store_row.id,
                internal_sku=internal_sku,
                confidence="high" if idx % 6 != 0 else "medium",
                source="manual" if idx % 4 != 0 else "ai",
                state="confirmed" if idx % 7 != 0 else "suggested",
                version=1,
                created_at=now - timedelta(days=24),
                updated_at=now - timedelta(days=1),
                provenance_json={"source": "realistic_seed"},
            )
        )
        session.add(
            SkuCost(
                id=demo_uuid(f"cost.{internal_sku}.{current_period}"),
                internal_sku=internal_sku,
                valid_from=now - timedelta(days=45),
                valid_to=None,
                unit_cost=unit_cost,
                currency="CNY",
                freight_per_unit=freight_unit,
                source_batch_id=None,
                period=current_period,
                source="purchase",
                status="effective",
                version=1,
                created_at=now - timedelta(days=24),
                updated_at=now - timedelta(days=1),
                provenance_json={"source": "realistic_seed"},
            )
        )

    # 补充跨店多站点 Listing + Mapping(使总 Listing 达到 65 条)
    cross_store_extras: tuple[tuple[str, str, str, str, Decimal, str], ...] = (
        ("INT-CUP-500", "Amazon.com", "CUP-US2-500", "B0CS500US2", Decimal("29.9000"), "USD"),
        ("INT-EAR-PRO", "shopify-main", "EAR-SH-PRO", "SH-EAR-PRO", Decimal("84.0000"), "USD"),
        ("INT-LAMP-02", "Amazon.de", "LAMP-DE2-02", "B0CSLAMPDE", Decimal("49.9000"), "EUR"),
        ("INT-HUB-7IN1", "Amazon.com", "HUB-US2-07", "B0CSHUB7U2", Decimal("35.9000"), "USD"),
        ("INT-STAND-AL", "amazon-us", "STAND-US-01", "B0CSSTNDUS", Decimal("39.9000"), "USD"),
    )
    for internal_sku, store_name, plat_sku, asin_val, price_val, ccy_val in cross_store_extras:
        st_row = stores_by_name[store_name]
        session.add(
            Listing(
                id=demo_uuid(f"listing.extra.{store_name}.{plat_sku}"),
                store_id=st_row.id,
                platform_sku=plat_sku,
                asin=asin_val,
                price=price_val,
                currency=ccy_val,
                status="active",
                version=1,
                created_at=now - timedelta(days=15),
                updated_at=now - timedelta(days=1),
                provenance_json={"source": "realistic_seed"},
            )
        )
        session.add(
            SkuMapping(
                id=demo_uuid(f"skumap.extra.{store_name}.{plat_sku}"),
                platform_sku=plat_sku,
                store_id=st_row.id,
                internal_sku=internal_sku,
                confidence="high",
                source="rule",
                state="confirmed",
                version=1,
                created_at=now - timedelta(days=15),
                updated_at=now - timedelta(days=1),
                provenance_json={"source": "realistic_seed"},
            )
        )

    # 8 套组合装 Bundle
    bundle_defs: tuple[tuple[str, list[dict[str, Any]], bool], ...] = (
        (
            "BND-DRINK-DUO",
            [{"internalSku": "INT-CUP-500", "qty": 1}, {"internalSku": "INT-MUG-300", "qty": 1}],
            True,
        ),
        (
            "BND-DESK-PRO",
            [
                {"internalSku": "INT-LAMP-02", "qty": 1},
                {"internalSku": "INT-STAND-AL", "qty": 1},
                {"internalSku": "INT-HUB-7IN1", "qty": 1},
            ],
            True,
        ),
        (
            "BND-TRAVEL-KIT",
            [
                {"internalSku": "INT-BAG-01", "qty": 1},
                {"internalSku": "INT-CUBE-SET6", "qty": 1},
                {"internalSku": "INT-WASH-BAG", "qty": 1},
            ],
            True,
        ),
        (
            "BND-COFFEE-BAR",
            [
                {"internalSku": "INT-KETTLE-600", "qty": 1},
                {"internalSku": "INT-GRIND-PRO", "qty": 1},
                {"internalSku": "INT-SCALE-CF", "qty": 1},
            ],
            True,
        ),
        (
            "BND-POWER-DUO",
            [
                {"internalSku": "INT-GAN-100W", "qty": 1},
                {"internalSku": "INT-PB-20K", "qty": 1},
                {"internalSku": "INT-CABLE-2M", "qty": 2},
            ],
            True,
        ),
        (
            "BND-CAMP-SET",
            [
                {"internalSku": "INT-TENT-2P", "qty": 1},
                {"internalSku": "INT-CHAIR-FLD", "qty": 2},
                {"internalSku": "INT-LANTERN-LED", "qty": 1},
            ],
            True,
        ),
        (
            "BND-PET-CARE",
            [
                {"internalSku": "INT-PET-FEED4L", "qty": 1},
                {"internalSku": "INT-PET-FTN3L", "qty": 1},
            ],
            True,
        ),
        (
            "BND-WORK-START",
            [
                {"internalSku": "INT-KB-MECH75", "qty": 1},
                {"internalSku": "INT-MOUSE-ERG", "qty": 1},
                {"internalSku": "INT-DESK-MAT", "qty": 1},
            ],
            False,
        ),
    )
    for b_sku, comps, is_act in bundle_defs:
        session.add(
            Bundle(
                id=demo_uuid(f"bundle.{b_sku}"),
                bundle_sku=b_sku,
                components_json=comps,
                active=is_act,
                version=1,
                created_at=now - timedelta(days=18),
                updated_at=now - timedelta(days=1),
                provenance_json={"source": "realistic_seed"},
            )
        )

    _ = (store_us, store_de, store_sh)
    session.flush()
    return sku_by_code


def seed_warehouses_and_inventory(
    session: Session,
    *,
    admin_id: UUID,
    sku_by_code: dict[str, Sku],
    now: datetime,
) -> dict[str, Warehouse]:
    """播种 8 个实体仓库、32 个批次、96 条结存、流水、出入库调拨单、盘点单与合法枚举预警."""
    wh_defs = (
        ("sz", "深圳坂田中心备货仓", "domestic", "CN", "陈伟"),
        ("nb", "宁波北仑出口集散仓", "domestic", "CN", "林雪"),
        ("dg", "东莞松山湖智造总仓", "domestic", "CN", "周明"),
        ("fba_ont8", "Amazon FBA 美西 ONT8 仓", "FBA", "US", "Amazon US"),
        ("fba_abe8", "Amazon FBA 美东 ABE8 仓", "FBA", "US", "Amazon US"),
        ("fba_fra3", "Amazon FBA 德国 FRA3 仓", "FBA", "DE", "Amazon DE"),
        ("la_os", "洛杉矶自营海外仓", "overseas", "US", "Michael Lin"),
        ("de_ret", "法兰克福售后退件整理仓", "overseas", "DE", "Klaus Weber"),
    )
    warehouses: dict[str, Warehouse] = {}
    for key, name, kind, country, owner in wh_defs:
        row = Warehouse(
            id=demo_uuid(f"warehouse.{key}"),
            name=name,
            kind=kind,
            country=country,
            owner=owner,
            status="active",
            version=1,
            created_by=admin_id,
            created_at=now - timedelta(days=60),
            updated_at=now - timedelta(days=1),
        )
        session.add(row)
        warehouses[key] = row
    session.flush()

    ordered_skus = [sku_by_code[k] for k in sorted(sku_by_code.keys()) if k != "INT-COST-GAP"]
    today_date = now.astimezone(UTC).date()
    batches: list[Batch] = []
    batch_by_sku: dict[str, Batch] = {}

    # 为前 32 个主打 SKU 创建正式批次与效期档案
    for idx, sku_row in enumerate(ordered_skus[:32]):
        batch_no = f"LOT-2026{(idx % 3) + 9:02d}-{idx + 1:02d}"
        exp_days = 20 if idx in (2, 14) else 180 + idx * 15
        b_row = Batch(
            id=demo_uuid(f"batch.{sku_row.internal_sku}.{batch_no}"),
            batch_no=batch_no,
            internal_sku=sku_row.internal_sku,
            expires_at=today_date + timedelta(days=exp_days),
            version=1,
            created_at=now - timedelta(days=30),
            updated_at=now - timedelta(days=1),
        )
        session.add(b_row)
        batches.append(b_row)
        batch_by_sku[sku_row.internal_sku] = b_row
    session.flush()

    # 为 32 个重点 SKU 分布播种 3 个仓库共 96 条 StockBalance, 并保留特定锚点数量
    wh_rotation = ("sz", "fba_ont8", "la_os", "nb", "fba_abe8", "fba_fra3", "dg", "de_ret")
    anchor_balances: dict[tuple[str, str], tuple[int, int, Decimal]] = {
        ("sz", "INT-CUP-500"): (860, 120, Decimal("38.0000")),
        ("fba_ont8", "INT-CUP-500"): (145, 32, Decimal("53.0000")),
        ("la_os", "INT-CUP-500"): (310, 20, Decimal("51.0000")),
        ("sz", "INT-EAR-PRO"): (220, 60, Decimal("132.0000")),
        ("fba_fra3", "INT-PAD-A5"): (740, 10, Decimal("22.0000")),
    }
    doc_ref_id = demo_uuid("invdoc.seed.init")

    for idx, sku_row in enumerate(ordered_skus[:32]):
        b_row = batch_by_sku[sku_row.internal_sku]
        candidates: list[str] = []
        if sku_row.internal_sku == "INT-CUP-500":
            candidates.extend(["sz", "fba_ont8", "la_os"])
        elif sku_row.internal_sku == "INT-EAR-PRO":
            candidates.append("sz")
        elif sku_row.internal_sku == "INT-PAD-A5":
            candidates.append("fba_fra3")
        for offset in (0, 2, 5, 1, 3, 4):
            w = wh_rotation[(idx + offset) % len(wh_rotation)]
            if w not in candidates:
                candidates.append(w)
            if len(candidates) == 3:
                break
        wh_triplet = tuple(candidates[:3])

        for pos, wh_key in enumerate(wh_triplet):
            pair_key = (wh_key, sku_row.internal_sku)
            anchor = anchor_balances.get(pair_key)
            if anchor is not None:
                on_hand, reserved, unit_cost = anchor
            else:
                on_hand = 240 + ((idx * 37 + pos * 83) % 520)
                reserved = 12 + ((idx * 7 + pos * 11) % 45)
                unit_cost = Decimal(str(35 + ((idx * 13 + pos * 7) % 120))) + Decimal("0.0000")
            balance_amt = (Decimal(on_hand) * unit_cost).quantize(Decimal("0.0001"))

            session.add(
                StockBalance(
                    id=demo_uuid(f"stock.{wh_key}.{sku_row.internal_sku}.{b_row.batch_no}"),
                    warehouse_id=warehouses[wh_key].id,
                    internal_sku=sku_row.internal_sku,
                    batch_id=b_row.id,
                    batch_key=b_row.batch_no,
                    on_hand=on_hand,
                    reserved=reserved,
                    balance_amount_minor=balance_amt,
                    currency="CNY",
                    moving_avg_unit_cost=format(unit_cost, "f"),
                    is_sellable=(wh_key != "de_ret"),
                    version=1,
                    updated_at=now - timedelta(hours=idx % 12),
                )
            )
            if pos < 2:
                session.add(
                    StockMovement(
                        id=demo_uuid(f"move.{wh_key}.{sku_row.internal_sku}.{pos}"),
                        warehouse_id=warehouses[wh_key].id,
                        internal_sku=sku_row.internal_sku,
                        batch_id=b_row.id,
                        qty_delta=on_hand,
                        value_delta_minor=balance_amt,
                        currency="CNY",
                        balance_qty=on_hand,
                        balance_value_minor=balance_amt,
                        moving_avg_unit_cost=format(unit_cost, "f"),
                        source_type="inventory_doc_in" if pos == 0 else "purchase_receipt",
                        source_id=doc_ref_id,
                        posted_at=now - timedelta(days=10 - pos, hours=idx % 8),
                    )
                )

    # 12 张出入库单 & 跨仓调拨单(含 in / out / transfer, draft & posted)
    inv_doc_specs: tuple[
        tuple[str, str, str | None, str | None, str | None, str, str, int, Decimal], ...
    ] = (
        ("doc1", "in", "sz", None, None, "posted", "INT-CUP-500", 500, Decimal("19000.0000")),
        ("doc2", "in", "dg", None, None, "posted", "INT-EAR-PRO", 300, Decimal("39600.0000")),
        ("doc3", "in", "nb", None, None, "draft", "INT-BAG-01", 400, Decimal("17600.0000")),
        ("doc4", "in", "sz", None, None, "posted", "INT-KETTLE-600", 200, Decimal("22400.0000")),
        ("doc5", "out", "la_os", None, None, "posted", "INT-TEE-M", 60, Decimal("2520.0000")),
        ("doc6", "out", "sz", None, None, "posted", "INT-HUB-7IN1", 120, Decimal("6840.0000")),
        ("doc7", "out", "fba_fra3", None, None, "draft", "INT-BOT-750", 45, Decimal("1530.0000")),
        (
            "doc8",
            "transfer",
            None,
            "sz",
            "fba_ont8",
            "posted",
            "INT-CUP-500",
            200,
            Decimal("7600.0000"),
        ),
        (
            "doc9",
            "transfer",
            None,
            "dg",
            "fba_abe8",
            "posted",
            "INT-GAN-100W",
            300,
            Decimal("25800.0000"),
        ),
        (
            "doc10",
            "transfer",
            None,
            "nb",
            "fba_fra3",
            "draft",
            "INT-THERM-1L",
            180,
            Decimal("10800.0000"),
        ),
        (
            "doc11",
            "transfer",
            None,
            "sz",
            "la_os",
            "posted",
            "INT-LAMP-02",
            150,
            Decimal("13800.0000"),
        ),
        (
            "doc12",
            "transfer",
            None,
            "fba_fra3",
            "de_ret",
            "draft",
            "INT-PAD-A5",
            40,
            Decimal("880.0000"),
        ),
    )
    for d_key, kind, wh_k, src_k, dst_k, status, sku_c, qty, amt in inv_doc_specs:
        d_id = demo_uuid(f"invdoc.{d_key}")
        session.add(
            InventoryDoc(
                id=d_id,
                kind=kind,
                warehouse_id=warehouses[wh_k].id if wh_k is not None else None,
                source_warehouse_id=warehouses[src_k].id if src_k is not None else None,
                destination_warehouse_id=warehouses[dst_k].id if dst_k is not None else None,
                status=status,
                reverse_reason=None,
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=5),
                updated_at=now - timedelta(hours=6),
                posted_at=(now - timedelta(days=4)) if status == "posted" else None,
                reversed_at=None,
            )
        )
        session.add(
            InventoryDocLine(
                id=demo_uuid(f"invdocline.{d_key}.1"),
                doc_id=d_id,
                line_no=1,
                internal_sku=sku_c,
                qty=qty,
                batch_id=batch_by_sku[sku_c].id if sku_c in batch_by_sku else None,
                amount_minor=amt,
                currency="CNY",
                posted_amount_minor=amt if status == "posted" else None,
            )
        )

    # 6 张仓库盘点单(覆盖 draft / counting / approved / posted)
    count_specs: tuple[tuple[str, str, str, str, int, int | None, str], ...] = (
        ("cnt1", "sz", "posted", "INT-CUP-500", 860, 858, "深圳中心仓月度抽盘（微差 2 件已过账）"),
        ("cnt2", "fba_ont8", "counting", "INT-EAR-PRO", 580, 578, "美西 ONT8 FBA 仓旺季复盘中"),
        ("cnt3", "nb", "draft", "INT-BAG-01", 520, None, "宁波集散仓月终全盘计划"),
        ("cnt4", "la_os", "approved", "INT-STAND-AL", 390, 392, "洛杉矶海外仓盘盈 2 件待过账"),
        ("cnt5", "fba_fra3", "posted", "INT-BOT-750", 380, 380, "德国 FRA3 仓账实完全相符"),
        ("cnt6", "dg", "draft", "INT-GAN-100W", 410, None, "东莞总仓新品上架初盘"),
    )
    for c_key, wh_k, status, sku_c, book_qty, cnt_qty, note in count_specs:
        c_id = demo_uuid(f"stockcount.{c_key}")
        session.add(
            StockCount(
                id=c_id,
                warehouse_id=warehouses[wh_k].id,
                status=status,
                note=note,
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=3),
                updated_at=now - timedelta(hours=3),
                posted_at=(now - timedelta(days=1)) if status == "posted" else None,
            )
        )
        session.add(
            StockCountLine(
                id=demo_uuid(f"stockcountline.{c_key}.1"),
                count_id=c_id,
                line_no=1,
                internal_sku=sku_c,
                batch_id=batch_by_sku[sku_c].id if sku_c in batch_by_sku else None,
                book_qty=book_qty,
                count_qty=cnt_qty,
            )
        )

    # 10 条库存预警(全部使用合法枚举 below_safety / overstock / near_expiry)
    alert_defs: tuple[tuple[str, str, str, str, int, int, date | None], ...] = (
        ("fba_ont8", "INT-CUP-500", "below_safety", "open", 145, 220, None),
        ("sz", "INT-EAR-PRO", "below_safety", "open", 220, 300, None),
        ("fba_fra3", "INT-PAD-A5", "overstock", "open", 740, 200, None),
        ("fba_abe8", "INT-GAN-100W", "below_safety", "open", 96, 180, None),
        ("fba_ont8", "INT-PET-FEED4L", "below_safety", "open", 65, 150, None),
        ("la_os", "INT-TENT-2P", "below_safety", "acked", 48, 100, None),
        ("sz", "INT-BOX-LINEN", "overstock", "open", 690, 260, None),
        ("nb", "INT-THERM-1L", "near_expiry", "open", 180, 120, today_date + timedelta(days=20)),
        ("fba_fra3", "INT-PACK-35L", "below_safety", "acked", 75, 140, None),
        ("dg", "INT-KETTLE-600", "near_expiry", "open", 140, 90, today_date + timedelta(days=24)),
    )
    for wh_key, sku_code, kind, a_status, curr_qty, threshold_qty, exp_dt in alert_defs:
        b_row = batch_by_sku[sku_code] if sku_code in batch_by_sku else batches[0]
        session.add(
            InventoryAlert(
                id=demo_uuid(f"alert.{wh_key}.{sku_code}.{kind}"),
                warehouse_id=warehouses[wh_key].id,
                internal_sku=sku_code,
                batch_id=b_row.id,
                batch_key=b_row.batch_no,
                kind=kind,
                status=a_status,
                current_qty=curr_qty,
                threshold_qty=threshold_qty,
                expires_at=exp_dt,
                acked_by=admin_id if a_status == "acked" else None,
                acked_at=(now - timedelta(hours=5)) if a_status == "acked" else None,
                version=1,
                created_at=now - timedelta(hours=24),
                updated_at=now - timedelta(hours=4),
            )
        )
    session.flush()
    return warehouses


__all__ = ["seed_brands_and_categories", "seed_catalog_and_costs", "seed_warehouses_and_inventory"]
