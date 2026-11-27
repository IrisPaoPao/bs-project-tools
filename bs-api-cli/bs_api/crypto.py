"""V2.0 请求/响应加解密、SHA-512 验签、业务 message 解码与凭证文件落盘。"""

import base64
import binascii
import copy
import hashlib
import json
from pathlib import Path
import re
from typing import Any
import uuid

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad


SUPPORTED_VERSION = "2.0"
CHARSET = "utf-8"

# 凭证下载接口返回的二进制 Base64 字段映射
BINARY_FIELD_EXTENSIONS = {
    "voucherFile": ".pdf",
    "voucherXml": ".xml",
}
OMIT_BASE64_THRESHOLD = 512


class ApiError(Exception):
    """CLI 与接口调用基础异常。"""


class CryptoError(ApiError):
    """加解密、密钥校验或签名校验异常。"""


def sha512_hex(data: str) -> str:
    """按 UTF-8 编码计算小写十六进制 SHA-512 摘要。"""
    return hashlib.sha512(data.encode(CHARSET)).hexdigest()


def extract_aes_key(app_key: str) -> bytes:
    """按协议约定截取 app_key[2:18] 作为 AES-128 密钥（必须为 16 字节）。"""
    if not isinstance(app_key, str) or len(app_key) < 18:
        raise CryptoError("app_key 长度不足 18 个字符，无法截取 AES-128 密钥")
    key_bytes = app_key[2:18].encode(CHARSET)
    if len(key_bytes) != 16:
        raise CryptoError(f"app_key[2:18] UTF-8 编码长度必须为 16 字节，实际为 {len(key_bytes)} 字节")
    return key_bytes


def aes_encrypt(content: str, key: bytes) -> str:
    """使用 AES-128-ECB + PKCS7 加密明文并返回小写十六进制串。"""
    cipher = AES.new(key, AES.MODE_ECB)
    padded = pad(content.encode(CHARSET), AES.block_size)
    return cipher.encrypt(padded).hex()


def aes_decrypt(encrypted_hex: str, key: bytes) -> str:
    """解密小写十六进制 AES-128-ECB + PKCS7 密文并返回 UTF-8 字符串。"""
    if not isinstance(encrypted_hex, str) or not encrypted_hex.strip():
        raise CryptoError("密文 data 为空")
    try:
        raw_bytes = bytes.fromhex(encrypted_hex.strip())
    except ValueError as exc:
        raise CryptoError(f"密文不是有效的十六进制字符串: {exc}") from None
    try:
        cipher = AES.new(key, AES.MODE_ECB)
        decrypted = cipher.decrypt(raw_bytes)
        unpadded = unpad(decrypted, AES.block_size)
        return unpadded.decode(CHARSET)
    except (ValueError, UnicodeDecodeError) as exc:
        raise CryptoError(f"AES 解密或去填充失败: {exc}") from None


def _ensure_supported_version(version: str) -> str:
    ver = str(version or SUPPORTED_VERSION)
    if ver != SUPPORTED_VERSION:
        raise CryptoError(f"当前仅支持加密版本 2.0，不支持: {ver}")
    return ver


def encrypt_request(
    app_id: str,
    app_key: str,
    data: dict[str, Any],
    *,
    version: str = SUPPORTED_VERSION,
    noise: str | None = None,
) -> dict[str, str]:
    """按 Api-Tool-Plus V2.0 协议封装并签名请求信封。"""
    ver = _ensure_supported_version(version)
    if not app_id:
        raise CryptoError("app_id 不能为空")
    if not isinstance(data, dict):
        raise CryptoError("业务请求参数必须是 JSON 对象")

    # 与原工具 api_client.py 保持一致：紧凑 JSON（默认 ensure_ascii=True）-> Base64 -> AES-128-ECB
    json_data = json.dumps(data, separators=(",", ":"))
    base64_data = base64.b64encode(json_data.encode(CHARSET)).decode(CHARSET)
    aes_key = extract_aes_key(app_key)
    encrypted_data = aes_encrypt(base64_data, aes_key)

    actual_noise = noise if noise is not None else uuid.uuid4().hex
    sign = sha512_hex(f"{app_id}{encrypted_data}{actual_noise}{ver}{app_key}")

    return {
        "appid": app_id,
        "data": encrypted_data,
        "noise": actual_noise,
        "sign": sign,
        "version": ver,
    }


def decrypt_response(
    app_id: str,
    app_key: str,
    resp_json: dict[str, Any],
    *,
    version: str = SUPPORTED_VERSION,
) -> dict[str, Any]:
    """校验服务端响应 SHA-512 签名并解密为业务响应字典。"""
    ver = _ensure_supported_version(version)
    if not isinstance(resp_json, dict):
        raise CryptoError("响应体不是 JSON 对象")

    missing = [k for k in ("data", "noise", "sign") if not resp_json.get(k)]
    if missing:
        preview = json.dumps(resp_json, ensure_ascii=False)[:300]
        raise CryptoError(f"响应缺少加密字段 {missing}（可能为明文错误响应）: {preview}")

    encrypted_data = str(resp_json["data"])
    noise = str(resp_json["noise"])
    sign = str(resp_json["sign"])

    expected_sign = sha512_hex(f"{app_id}{encrypted_data}{noise}{ver}{app_key}")
    if expected_sign.lower() != sign.lower():
        raise CryptoError("响应签名校验失败")

    aes_key = extract_aes_key(app_key)
    decrypted_b64 = aes_decrypt(encrypted_data, aes_key)
    try:
        decoded_json = base64.b64decode(decrypted_b64.encode(CHARSET), validate=True).decode(CHARSET)
        parsed = json.loads(decoded_json)
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise CryptoError(f"解密后 Base64/JSON 解析失败: {exc}") from None

    if not isinstance(parsed, dict):
        raise CryptoError("解密后的业务响应不是 JSON 对象")
    return parsed


def _is_clean_text(text: str) -> bool:
    """过滤二进制乱码，仅允许常规可打印文本及换行/制表符。"""
    for ch in text:
        code = ord(ch)
        if code < 32 and ch not in ("\r", "\n", "\t"):
            return False
    return True


def decode_business_message(payload: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """尝试将业务响应中的 JSON 字符串或 Base64 编码的 message 解码为结构化数据。"""
    copied = copy.deepcopy(payload)
    msg = copied.get("message")
    if not isinstance(msg, str) or not msg.strip():
        return copied, False

    stripped = msg.strip()

    # 1. 优先尝试直接解析 JSON 对象或数组
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, (dict, list)):
            copied["message"] = parsed
            return copied, True
    except ValueError:
        pass

    # 2. 尝试按 Base64 解码为 UTF-8（凭证接口 message 规范为 Base64(JSON)）
    try:
        raw = base64.b64decode(stripped.encode("ascii"), validate=True)
        text = raw.decode(CHARSET)
    except (UnicodeEncodeError, binascii.Error, UnicodeDecodeError):
        return copied, False

    try:
        parsed = json.loads(text)
        if isinstance(parsed, (dict, list)):
            copied["message"] = parsed
            return copied, True
    except ValueError:
        pass

    if _is_clean_text(text):
        copied["message"] = text
        return copied, True

    return copied, False


def _sanitize_prefix(prefix: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (prefix or "").strip()).strip("._-")
    return cleaned or "voucher"


def handle_voucher_binaries(
    message: Any,
    *,
    save_dir: Path | None = None,
    file_prefix: str = "voucher",
    show_binary: bool = False,
) -> tuple[Any, list[dict[str, Any]]]:
    """处理 downloadVoucherByCode 返回的 voucherFile/voucherXml Base64 字段。"""
    if not isinstance(message, dict):
        return message, []

    copied = copy.deepcopy(message)
    saved_files: list[dict[str, Any]] = []
    safe_prefix = _sanitize_prefix(file_prefix)

    if save_dir is not None:
        save_dir = Path(save_dir).expanduser()

    for field, ext in BINARY_FIELD_EXTENSIONS.items():
        val = copied.get(field)
        if not isinstance(val, str) or not val.strip():
            continue

        if save_dir is not None:
            try:
                raw_bytes = base64.b64decode(val.strip().encode("ascii"), validate=True)
            except (UnicodeEncodeError, binascii.Error) as exc:
                raise ApiError(f"字段 {field} 不是有效的 Base64 内容: {exc}") from None

            save_dir.mkdir(parents=True, exist_ok=True)
            target = (save_dir / f"{safe_prefix}{ext}").resolve()
            target.write_bytes(raw_bytes)
            saved_files.append({"field": field, "path": str(target), "bytes": len(raw_bytes)})
            if not show_binary:
                copied[field] = {"saved_to": str(target), "bytes": len(raw_bytes)}
        elif not show_binary and len(val) > OMIT_BASE64_THRESHOLD:
            copied[field] = {
                "omitted_base64": True,
                "chars": len(val),
                "hint": "使用 --save-dir 落盘或 --show-binary 查看原文",
            }

    return copied, saved_files
