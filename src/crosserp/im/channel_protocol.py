"""可插拔 IM 审批渠道协议、插件清单、HMAC-SHA256 验签与确定性决策命令解析。"""

# ruff: noqa: RUF001, RUF002

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, Protocol
from urllib.parse import urlencode
from uuid import UUID

from crosserp.api.errors import APIError, ErrorCode

CALLBACK_TIMESTAMP_WINDOW_SECONDS = 300
SUPPORTED_IM_CHANNELS: tuple[str, ...] = ("feishu", "wecom", "dingtalk")


class CallbackSecurityError(Exception):
    """IM 回调验签或载荷校验失败异常（携带安全事件原因码）。"""

    def __init__(self, reason: str, message: str, *, status_code: int = 403) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class ChannelManifest:
    """IM 审批渠道插件清单。"""

    key: str
    name: str
    version: str
    capabilities: tuple[str, ...]
    config_schema: dict[str, Any]
    secrets: tuple[str, ...]
    required_permissions: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """转换为对外返回的驼峰结构。"""
        return {
            "key": self.key,
            "name": self.name,
            "version": self.version,
            "capabilities": list(self.capabilities),
            "configSchema": self.config_schema,
            "secrets": list(self.secrets),
            "requiredPermissions": list(self.required_permissions),
        }


@dataclass(frozen=True)
class ApprovalCardSummary:
    """IM 审批卡片渲染摘要（确定性、无外网请求）。"""

    approval_id: str
    channel: str
    title: str
    target_type: str
    target_id: str
    approval_type: str
    state: str
    amount: Decimal | None
    currency: str
    web_only_threshold_amount: Decimal
    web_only: bool
    actions_enabled: bool
    content_hash: str
    expires_at: datetime | None
    requested_by: str


@dataclass(frozen=True)
class VerifiedCallback:
    """通过 HMAC-SHA256 签名与时间戳窗口校验后的 IM 回调载荷。"""

    channel: str
    nonce: str
    timestamp: int
    external_user_id: str
    approval_id: str
    decision: Literal["approve", "reject"]
    comment: str
    content_hash: str
    raw_payload: dict[str, Any]


@dataclass(frozen=True)
class DecisionCommand:
    """渠道适配器产出的标准审批决策命令（唯一交付平台统一审批网关）。"""

    approval_id: UUID
    decision: Literal["approve", "reject"]
    comment: str
    content_hash: str
    external_user_id: str
    channel: str
    nonce: str


class ApprovalChannel(Protocol):
    """可插拔 IM 审批渠道协议：只负责格式转换、验签与沙盒 URL 构造。"""

    def manifest(self) -> ChannelManifest:
        """返回插件清单。"""
        ...

    def build_oauth_authorize_url(self, *, state: str, redirect_uri: str) -> str:
        """构造确定性 OAuth 授权跳转地址（不发公网请求）。"""
        ...

    def parse_oauth_callback(
        self,
        *,
        state: str,
        external_user_id: str | None,
        code: str | None,
    ) -> tuple[str, str]:
        """校验并解析 OAuth 回调参数，返回 (state, external_user_id)。"""
        ...

    def render_approval_card(self, summary: ApprovalCardSummary) -> dict[str, Any]:
        """渲染渠道卡片摘要（超额时禁用交互按钮并引导回网页端）。"""
        ...

    def verify_callback(
        self,
        raw: Mapping[str, Any],
        *,
        secret: str,
        signature_header: str | None,
        timestamp_header: str | None,
        now_ts: int,
    ) -> VerifiedCallback:
        """校验 HMAC-SHA256 签名、±300s 时间戳窗口与关键字段。"""
        ...

    def parse_decision(self, verified: VerifiedCallback) -> DecisionCommand:
        """确定性解析为平台标准 DecisionCommand。"""
        ...

    def health_check(self) -> dict[str, Any]:
        """返回沙盒适配器健康状态。"""
        ...


def compute_callback_signature(
    secret: str,
    *,
    channel: str,
    timestamp: int,
    nonce: str,
    approval_id: str,
    external_user_id: str,
    decision: str,
    content_hash: str,
) -> str:
    """计算标准 HMAC-SHA256 回调签名（hex 摘要）。"""
    signing_input = "\n".join(
        (
            channel,
            str(timestamp),
            nonce,
            approval_id,
            external_user_id,
            decision,
            content_hash,
        )
    )
    return hmac.new(
        secret.encode("utf-8"),
        signing_input.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _require_non_empty_field(raw: Mapping[str, Any], key: str, *, reason: str) -> str:
    if key not in raw or raw[key] is None:
        raise CallbackSecurityError(reason, f"IM 回调缺少必填字段: {key}")
    value = str(raw[key]).strip()
    if not value:
        raise CallbackSecurityError(reason, f"IM 回调字段不能为空: {key}")
    return value


def _extract_signature(raw: Mapping[str, Any], signature_header: str | None) -> str:
    candidate: str | None
    candidate = None
    if signature_header is not None and signature_header.strip():
        candidate = signature_header.strip()
    elif "signature" in raw and raw["signature"] is not None:
        candidate = str(raw["signature"]).strip()
    if candidate is None or not candidate:
        raise CallbackSecurityError("missing_signature", "IM 回调缺少签名")
    if candidate.startswith("sha256="):
        return candidate[7:].strip().lower()
    return candidate.lower()


def _extract_timestamp(raw: Mapping[str, Any], timestamp_header: str | None) -> int:
    raw_value: Any
    raw_value = None
    if timestamp_header is not None and timestamp_header.strip():
        raw_value = timestamp_header.strip()
    elif "timestamp" in raw and raw["timestamp"] is not None:
        raw_value = raw["timestamp"]
    if raw_value is None or isinstance(raw_value, bool):
        raise CallbackSecurityError("missing_timestamp", "IM 回调缺少时间戳")
    if isinstance(raw_value, float):
        raise CallbackSecurityError("invalid_timestamp", "IM 回调时间戳格式无效")
    try:
        return int(str(raw_value).strip())
    except ValueError as exc:
        raise CallbackSecurityError("invalid_timestamp", "IM 回调时间戳格式无效") from exc


def _build_channel_config_schema(channel_key: str, app_id_title: str) -> dict[str, Any]:
    return {
        "type": "object",
        "required": ["appId", "callbackSecret"],
        "properties": {
            "appId": {"type": "string", "title": app_id_title},
            "callbackSecret": {"type": "string", "format": "password", "title": "回调签名密钥"},
            "webhookBaseUrl": {
                "type": "string",
                "default": f"https://sandbox.im.local/{channel_key}",
            },
        },
    }


class _BaseHmacApprovalChannel:
    """基于统一 HMAC-SHA256 签名规范的可插拔 IM 审批渠道基类。"""

    def __init__(self, manifest: ChannelManifest) -> None:
        self._manifest = manifest

    def manifest(self) -> ChannelManifest:
        return self._manifest

    def build_oauth_authorize_url(self, *, state: str, redirect_uri: str) -> str:
        query = urlencode(
            {
                "channel": self._manifest.key,
                "state": state,
                "redirect_uri": redirect_uri,
            }
        )
        return f"https://sandbox.im.local/{self._manifest.key}/oauth/authorize?{query}"

    def parse_oauth_callback(
        self,
        *,
        state: str,
        external_user_id: str | None,
        code: str | None,
    ) -> tuple[str, str]:
        cleaned_state = state.strip()
        if not cleaned_state:
            raise CallbackSecurityError("missing_oauth_state", "缺少 OAuth state 参数")
        resolved_ext_id: str | None
        resolved_ext_id = None
        if external_user_id is not None and external_user_id.strip():
            resolved_ext_id = external_user_id.strip()
        elif code is not None and code.strip():
            resolved_ext_id = f"{self._manifest.key}:{code.strip()}"
        if resolved_ext_id is None or len(resolved_ext_id) > 128:
            raise CallbackSecurityError("missing_external_user_id", "缺少或无效的外部 IM 用户标识")
        return cleaned_state, resolved_ext_id

    def render_approval_card(self, summary: ApprovalCardSummary) -> dict[str, Any]:
        amount_text = "未指定" if summary.amount is None else f"{summary.amount} {summary.currency}"
        actions: list[dict[str, Any]]
        if summary.actions_enabled:
            actions = [
                {
                    "action": "approve",
                    "label": "同意",
                    "style": "primary",
                    "payload": {
                        "approvalId": summary.approval_id,
                        "decision": "approve",
                        "contentHash": summary.content_hash,
                    },
                },
                {
                    "action": "reject",
                    "label": "驳回",
                    "style": "danger",
                    "payload": {
                        "approvalId": summary.approval_id,
                        "decision": "reject",
                        "contentHash": summary.content_hash,
                    },
                },
            ]
        else:
            actions = []
        web_notice: str | None
        if summary.web_only:
            web_notice = (
                f"审批金额超过阈值 {summary.web_only_threshold_amount} {summary.currency}，"
                "请前往网页端审批中心处理"
            )
        elif summary.state != "pending":
            web_notice = f"审批单当前状态为 {summary.state}，卡片按钮已禁用"
        else:
            web_notice = None
        return {
            "channel": self._manifest.key,
            "channelName": self._manifest.name,
            "cardType": "approval_action_card",
            "approvalId": summary.approval_id,
            "title": summary.title,
            "targetType": summary.target_type,
            "targetId": summary.target_id,
            "approvalType": summary.approval_type,
            "state": summary.state,
            "amountDisplay": amount_text,
            "currency": summary.currency,
            "webOnlyThresholdAmount": str(summary.web_only_threshold_amount),
            "webOnly": summary.web_only,
            "actionsEnabled": summary.actions_enabled,
            "contentHash": summary.content_hash,
            "requestedBy": summary.requested_by,
            "expiresAt": None if summary.expires_at is None else summary.expires_at.isoformat(),
            "notice": web_notice,
            "actions": actions,
        }

    def verify_callback(
        self,
        raw: Mapping[str, Any],
        *,
        secret: str,
        signature_header: str | None,
        timestamp_header: str | None,
        now_ts: int,
    ) -> VerifiedCallback:
        channel_key = self._manifest.key
        nonce = _require_non_empty_field(raw, "nonce", reason="missing_nonce")
        if len(nonce) > 128:
            raise CallbackSecurityError("invalid_nonce", "IM 回调 nonce 长度超过限制")
        external_user_id = _require_non_empty_field(
            raw, "externalUserId", reason="missing_external_user_id"
        )
        if len(external_user_id) > 128:
            raise CallbackSecurityError("invalid_external_user_id", "外部 IM 用户标识超长")
        approval_id = _require_non_empty_field(raw, "approvalId", reason="missing_approval_id")
        raw_decision = _require_non_empty_field(raw, "decision", reason="missing_decision").lower()
        if raw_decision not in {"approve", "reject"}:
            raise CallbackSecurityError(
                "invalid_decision", "IM 回调 decision 必须是 approve 或 reject"
            )
        decision: Literal["approve", "reject"] = (
            "approve" if raw_decision == "approve" else "reject"
        )
        content_hash = _require_non_empty_field(raw, "contentHash", reason="missing_content_hash")
        if len(content_hash) > 64:
            raise CallbackSecurityError("invalid_content_hash", "IM 回调 contentHash 长度无效")

        ts_value = _extract_timestamp(raw, timestamp_header)
        if abs(now_ts - ts_value) > CALLBACK_TIMESTAMP_WINDOW_SECONDS:
            raise CallbackSecurityError(
                "timestamp_expired",
                f"IM 回调时间戳超出 ±{CALLBACK_TIMESTAMP_WINDOW_SECONDS}s 安全窗口",
            )

        provided_sig = _extract_signature(raw, signature_header)
        expected_sig = compute_callback_signature(
            secret,
            channel=channel_key,
            timestamp=ts_value,
            nonce=nonce,
            approval_id=approval_id,
            external_user_id=external_user_id,
            decision=decision,
            content_hash=content_hash,
        )
        if not hmac.compare_digest(expected_sig, provided_sig):
            raise CallbackSecurityError("invalid_signature", "IM 回调 HMAC-SHA256 签名校验失败")

        comment_raw = raw["comment"] if "comment" in raw and raw["comment"] is not None else ""
        comment = str(comment_raw).strip()[:1000]
        return VerifiedCallback(
            channel=channel_key,
            nonce=nonce,
            timestamp=ts_value,
            external_user_id=external_user_id,
            approval_id=approval_id,
            decision=decision,
            comment=comment,
            content_hash=content_hash,
            raw_payload=dict(raw),
        )

    def parse_decision(self, verified: VerifiedCallback) -> DecisionCommand:
        try:
            approval_uuid = UUID(verified.approval_id)
        except ValueError as exc:
            raise CallbackSecurityError("invalid_approval_id", "审批单 ID 格式无效") from exc
        return DecisionCommand(
            approval_id=approval_uuid,
            decision=verified.decision,
            comment=verified.comment,
            content_hash=verified.content_hash,
            external_user_id=verified.external_user_id,
            channel=verified.channel,
            nonce=verified.nonce,
        )

    def health_check(self) -> dict[str, Any]:
        return {
            "channel": self._manifest.key,
            "status": "ok",
            "mode": "sandbox",
            "version": self._manifest.version,
        }


_CHANNEL_REGISTRY: dict[str, ApprovalChannel] = {
    "feishu": _BaseHmacApprovalChannel(
        ChannelManifest(
            key="feishu",
            name="飞书",
            version="1.0.0",
            capabilities=("send", "card", "binding", "callback"),
            config_schema=_build_channel_config_schema("feishu", "飞书 App ID"),
            secrets=("callbackSecret",),
            required_permissions=("integration:read", "approval:approve"),
        )
    ),
    "wecom": _BaseHmacApprovalChannel(
        ChannelManifest(
            key="wecom",
            name="企业微信",
            version="1.0.0",
            capabilities=("send", "card", "binding", "callback"),
            config_schema=_build_channel_config_schema("wecom", "企业微信 Corp ID / Agent ID"),
            secrets=("callbackSecret",),
            required_permissions=("integration:read", "approval:approve"),
        )
    ),
    "dingtalk": _BaseHmacApprovalChannel(
        ChannelManifest(
            key="dingtalk",
            name="钉钉",
            version="1.0.0",
            capabilities=("send", "card", "binding", "callback"),
            config_schema=_build_channel_config_schema("dingtalk", "钉钉 AppKey"),
            secrets=("callbackSecret",),
            required_permissions=("integration:read", "approval:approve"),
        )
    ),
}


def get_approval_channel(channel: str) -> ApprovalChannel:
    """按渠道 key 获取已注册的 ApprovalChannel 适配器。"""
    normalized = channel.strip().lower()
    if normalized not in _CHANNEL_REGISTRY:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"不支持的 IM 审批渠道: {channel}",
            details={"allowed": list(SUPPORTED_IM_CHANNELS)},
            status_code=422,
        )
    return _CHANNEL_REGISTRY[normalized]


def list_channel_manifests() -> list[dict[str, Any]]:
    """返回所有已注册 IM 审批渠道插件清单。"""
    return [_CHANNEL_REGISTRY[key].manifest().to_dict() for key in SUPPORTED_IM_CHANNELS]


__all__ = [
    "CALLBACK_TIMESTAMP_WINDOW_SECONDS",
    "SUPPORTED_IM_CHANNELS",
    "ApprovalCardSummary",
    "ApprovalChannel",
    "CallbackSecurityError",
    "ChannelManifest",
    "DecisionCommand",
    "VerifiedCallback",
    "compute_callback_signature",
    "get_approval_channel",
    "list_channel_manifests",
]
