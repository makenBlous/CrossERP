"""P5-03a 可插拔 IM 审批渠道协议、身份绑定、配置与防重放回调模块。"""

from __future__ import annotations

from crosserp.im.channel_protocol import (
    CALLBACK_TIMESTAMP_WINDOW_SECONDS,
    SUPPORTED_IM_CHANNELS,
    ApprovalCardSummary,
    ApprovalChannel,
    CallbackSecurityError,
    ChannelManifest,
    DecisionCommand,
    VerifiedCallback,
    compute_callback_signature,
    get_approval_channel,
    list_channel_manifests,
)
from crosserp.im.service import (
    IM_APPROVAL_SETTING_AAD,
    ImApprovalSettingsUpdateBody,
    ImBindingStartBody,
    ImCallbackRequestBody,
    delete_im_binding,
    get_im_approval_settings,
    get_my_im_bindings,
    handle_im_callback,
    handle_im_oauth_callback,
    preview_im_approval_card,
    start_im_binding,
    update_im_approval_settings,
)

__all__ = [
    "CALLBACK_TIMESTAMP_WINDOW_SECONDS",
    "IM_APPROVAL_SETTING_AAD",
    "SUPPORTED_IM_CHANNELS",
    "ApprovalCardSummary",
    "ApprovalChannel",
    "CallbackSecurityError",
    "ChannelManifest",
    "DecisionCommand",
    "ImApprovalSettingsUpdateBody",
    "ImBindingStartBody",
    "ImCallbackRequestBody",
    "VerifiedCallback",
    "compute_callback_signature",
    "delete_im_binding",
    "get_approval_channel",
    "get_im_approval_settings",
    "get_my_im_bindings",
    "handle_im_callback",
    "handle_im_oauth_callback",
    "list_channel_manifests",
    "preview_im_approval_card",
    "start_im_binding",
    "update_im_approval_settings",
]
