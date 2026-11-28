"""广告投放管理领域模块: 广告活动、花费报表导入、效果分析(ACoS/ROAS)与 SKU 分摊."""

from crosserp.ads.service import (
    AdAllocationItemInput,
    AdAllocationSetBody,
    AdImportMetaBody,
    ad_campaign_version,
    apply_ad_campaign_set_allocation,
    create_ad_import,
    list_ad_imports,
    list_allocations,
    list_campaigns,
    list_performance,
    set_campaign_allocation,
)

__all__ = [
    "AdAllocationItemInput",
    "AdAllocationSetBody",
    "AdImportMetaBody",
    "ad_campaign_version",
    "apply_ad_campaign_set_allocation",
    "create_ad_import",
    "list_ad_imports",
    "list_allocations",
    "list_campaigns",
    "list_performance",
    "set_campaign_allocation",
]
