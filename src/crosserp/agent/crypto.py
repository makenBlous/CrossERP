"""P4 智能体中心与外部集成凭证的 AES-256-GCM 加密密钥环与零回显工具."""

# ruff: noqa: RUF001, RUF002

from __future__ import annotations

import base64
import os
import secrets
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from pydantic import BaseModel, ConfigDict, ValidationError

from crosserp.api.errors import APIError, ErrorCode

DEFAULT_MODEL_CONFIG_AAD = b"crosserp:model_config:v1"
_MASK_MARKERS = ("****", "•••", "***")


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64u_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def _derive_dev_key(seed: bytes, version: str) -> bytes:
    kdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=f"crosserp-aead-{version}".encode(),
        info=b"crosserp-secret-keyring-v1",
    )
    return kdf.derive(seed)


def reject_masked_secret_input(value: str) -> str:
    """拒绝包含掩码字符或空白的凭证回写提交。"""
    cleaned = value.strip()
    if not cleaned:
        raise APIError(ErrorCode.VALIDATION_FAILED, "凭证不能为空", status_code=422)
    for marker in _MASK_MARKERS:
        if marker in cleaned:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "不能提交脱敏掩码作为新密钥，请留空保留原值或输入完整新密钥",
                status_code=422,
            )
    return cleaned


def mask_secret_fingerprint(value: str) -> str:
    """生成不可逆的脱敏展示指纹，仅保留极短前后缀。"""
    cleaned = value.strip()
    if len(cleaned) <= 8:
        return "****"
    return f"{cleaned[:3]}****{cleaned[-4:]}"


class _KeyRingPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    active: str
    keys: dict[str, str]


@dataclass(frozen=True)
class SecretKeyRing:
    """支持多版本主密钥轮换的 AES-256-GCM 密钥环。"""

    active_version: str
    keys: dict[str, bytes]

    @classmethod
    def from_env(cls) -> SecretKeyRing:
        """从环境变量加载密钥环；未配置生产环时派生测试/本机开发密钥。"""
        raw_ring_val = os.environ.get("CROSSERP_SECRET_KEYRING")
        raw_ring = raw_ring_val if raw_ring_val is not None else ""
        if raw_ring.strip():
            try:
                payload = _KeyRingPayload.model_validate_json(raw_ring)
            except ValidationError as exc:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED, "CROSSERP_SECRET_KEYRING 格式无效"
                ) from exc
            if payload.active not in payload.keys:
                raise APIError(ErrorCode.VALIDATION_FAILED, "CROSSERP_SECRET_KEYRING 缺少激活版本")
            keys: dict[str, bytes] = {}
            for ver, b64_key in payload.keys.items():
                key_bytes = _b64u_decode(b64_key)
                if len(key_bytes) != 32:
                    raise APIError(
                        ErrorCode.VALIDATION_FAILED, f"密钥版本 {ver} 长度必须为 32 字节"
                    )
                keys[ver] = key_bytes
            return cls(active_version=payload.active, keys=keys)

        raw_seed_val = os.environ.get("CROSSERP_SECRET_KEY")
        raw_seed = raw_seed_val if raw_seed_val is not None else "crosserp-local-dev-ephemeral-seed"
        return cls(
            active_version="v1", keys={"v1": _derive_dev_key(raw_seed.encode("utf-8"), "v1")}
        )

    def encrypt(self, plaintext: str, *, aad: bytes) -> tuple[str, str]:
        """使用激活主密钥加密字符串，返回 (版本标签, '<ver>:<b64url(nonce+ct+tag)>')."""
        key = self.keys[self.active_version]
        nonce = secrets.token_bytes(12)
        sealed = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), aad)
        token = f"{self.active_version}:{_b64u_encode(nonce + sealed)}"
        return self.active_version, token

    def decrypt(self, token: str, *, aad: bytes) -> str:
        """校验格式、版本、AAD 与 GCM Tag 并解密明文。"""
        if ":" not in token:
            raise APIError(ErrorCode.VALIDATION_FAILED, "密文格式损坏")
        version, encoded = token.split(":", 1)
        if version not in self.keys:
            raise APIError(ErrorCode.VALIDATION_FAILED, f"未知密钥版本: {version}")
        blob = _b64u_decode(encoded)
        if len(blob) < 28:
            raise APIError(ErrorCode.VALIDATION_FAILED, "密文长度损坏")
        nonce = blob[:12]
        ciphertext = blob[12:]
        try:
            plain = AESGCM(self.keys[version]).decrypt(nonce, ciphertext, aad)
        except InvalidTag as exc:
            raise APIError(ErrorCode.VALIDATION_FAILED, "密文完整性校验失败") from exc
        return plain.decode("utf-8")

    def rotate_ciphertext(self, token: str, *, aad: bytes) -> tuple[str, str]:
        """使用当前激活主密钥重加密历史版本密文。"""
        plaintext = self.decrypt(token, aad=aad)
        return self.encrypt(plaintext, aad=aad)


__all__ = [
    "DEFAULT_MODEL_CONFIG_AAD",
    "SecretKeyRing",
    "mask_secret_fingerprint",
    "reject_masked_secret_input",
]
