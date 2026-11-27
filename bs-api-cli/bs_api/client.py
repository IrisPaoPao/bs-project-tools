"""博思开放平台 / 行业应用 HTTP 客户端。"""

import json
from pathlib import Path
import time
from typing import Any

import requests

from .config import ResolvedProfile
from .crypto import (
    ApiError,
    decode_business_message,
    decrypt_response,
    encrypt_request,
    handle_voucher_binaries,
)


class ApiClient:
    """基于 HTTP + V2.0 加解密协议的服务端客户端，不依赖本地 GUI 或浏览器。"""

    def __init__(self, profile: ResolvedProfile, *, timeout: int = 30) -> None:
        self.profile = profile
        self.timeout = timeout
        self.session = requests.Session()

    def _request_json(self, method: str, url: str, **kwargs: Any) -> Any:
        try:
            resp = self.session.request(
                method,
                url,
                timeout=self.timeout,
                verify=self.profile.verify_tls,
                **kwargs,
            )
        except requests.RequestException as exc:
            raise ApiError(f"HTTP 请求失败 ({method} {url}): {exc}") from None

        if not (200 <= resp.status_code < 300):
            preview = resp.text[:300].strip()
            raise ApiError(f"HTTP {resp.status_code} ({method} {url}): {preview}")

        try:
            return resp.json()
        except ValueError:
            preview = resp.text[:300].strip()
            raise ApiError(f"服务端返回非 JSON 内容 ({method} {url}): {preview}") from None

    def get_type_list(self) -> list[Any]:
        """拉取分支/类型列表。"""
        url = f"{self.profile.url}/api/industryApiDemo/getTypeList"
        data = self._request_json("GET", url)
        if not isinstance(data, list):
            raise ApiError(f"getTypeList 返回非列表: {data!r}")
        return data

    def get_version_list(self) -> list[Any]:
        """拉取接口加密版本列表。"""
        url = f"{self.profile.url}/api/industryApiDemo/getVersionList"
        data = self._request_json("GET", url)
        if not isinstance(data, list):
            raise ApiError(f"getVersionList 返回非列表: {data!r}")
        return data

    def get_api_list(
        self,
        branch: str,
        *,
        api_version: str | None = None,
        debug_inner: bool = False,
        third_mode: bool = False,
    ) -> list[dict[str, Any]]:
        """拉取指定分支与 appId 下挂接的接口清单及默认 JSON 入参模板。"""
        if not branch:
            raise ApiError("branch 不能为空")
        ver = api_version or self.profile.encrypt_version
        url = f"{self.profile.url}/api/industryApiDemo/getAPIList"
        params = {
            "type": branch,
            "version": ver,
            "appId": self.profile.app_id,
            "debugInnerAPI": str(debug_inner).lower(),
            "thirdMode": str(third_mode).lower(),
        }
        data = self._request_json("GET", url, params=params)
        if not isinstance(data, list):
            raise ApiError(f"getAPIList 返回非列表: {data!r}")
        return data

    def call(
        self,
        method: str,
        branch: str,
        payload: dict[str, Any],
        *,
        api_version: str | None = None,
        dry_run: bool = False,
        decode_message: bool = True,
        save_dir: Path | None = None,
        file_prefix: str | None = None,
        show_binary: bool = False,
        show_envelope: bool = False,
    ) -> dict[str, Any]:
        """调用指定行业接口：加密、POST、验签、解密并可选解码内层 Base64 message。"""
        if not method:
            raise ApiError("method 不能为空")
        if not branch:
            raise ApiError("branch 不能为空")

        ver = api_version or self.profile.encrypt_version
        real_url = f"{self.profile.url}/api/{branch.lower()}/{method}"
        envelope = encrypt_request(
            self.profile.app_id,
            self.profile.app_key,
            payload,
            version=ver,
        )

        if dry_run:
            return {
                "dry_run": True,
                "url": real_url,
                "branch": branch,
                "method": method,
                "version": ver,
                "payload": payload,
                "envelope": envelope,
            }

        start = time.monotonic()
        resp_envelope = self._request_json(
            "POST",
            real_url,
            json=envelope,
            headers={"Content-Type": "application/json"},
        )
        elapsed_ms = int((time.monotonic() - start) * 1000)

        decrypted = decrypt_response(
            self.profile.app_id,
            self.profile.app_key,
            resp_envelope,
            version=ver,
        )

        raw_message = decrypted.get("message")
        transformed = False
        business_obj = decrypted
        if decode_message:
            business_obj, transformed = decode_business_message(decrypted)

        processed_message, saved_files = handle_voucher_binaries(
            business_obj.get("message"),
            save_dir=save_dir,
            file_prefix=file_prefix or method,
            show_binary=show_binary,
        )
        business_obj["message"] = processed_message

        result_code = business_obj.get("result")
        ok = True if result_code is None else str(result_code) == "S0000"

        output: dict[str, Any] = {
            "ok": ok,
            "url": real_url,
            "branch": branch,
            "method": method,
            "elapsed_ms": elapsed_ms,
        }
        # 保留服务端解密后的全部业务字段（常见为 result、message，亦兼容扩展字段）
        for key, value in business_obj.items():
            output[key] = value

        if saved_files:
            output["saved_files"] = saved_files
        if show_envelope:
            output["request_envelope"] = envelope
            output["response_envelope"] = resp_envelope
            if transformed:
                output["raw_message"] = raw_message

        return output
