"""私有连接配置管理、凭据脱敏与 Api-Tool-Plus 配置导入。"""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
import tempfile
from typing import Any
import zipfile

from .crypto import ApiError, SUPPORTED_VERSION


DEFAULT_CONFIG_PATH = "~/.config/bsq-api/config.json"


@dataclass(frozen=True)
class ResolvedProfile:
    """解析并校验后的完整运行时连接配置。"""

    name: str
    url: str
    app_id: str
    app_key: str
    default_branch: str | None = None
    encrypt_version: str = SUPPORTED_VERSION
    verify_tls: bool = True


def config_path(override: str | None = None) -> Path:
    """按 --config > BS_API_CONFIG > ~/.config/bsq-api/config.json 定位配置文件。"""
    raw = override or os.environ.get("BS_API_CONFIG") or DEFAULT_CONFIG_PATH
    return Path(raw).expanduser()


def _private_write(path: Path, content: str) -> None:
    """先写临时文件设置 0600 权限再原子替换，避免凭据泄露。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(content)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def load_config(path: Path) -> dict[str, Any]:
    """读取私有配置文件；文件不存在时返回空结构。"""
    path = Path(path)
    if not path.exists():
        return {"default_profile": None, "profiles": {}}
    if not path.is_file():
        raise ApiError(f"配置路径不是文件: {path}")
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise ApiError(f"私有配置文件权限过宽，请先执行 chmod 600 {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ApiError(f"读取配置失败 ({path}): {exc}") from None

    if not isinstance(data, dict) or not isinstance(data.get("profiles", {}), dict):
        raise ApiError(f"配置文件结构无效: {path}")
    data.setdefault("default_profile", None)
    data.setdefault("profiles", {})
    return data


def save_config(path: Path, cfg: dict[str, Any]) -> None:
    """原子保存私有配置文件，权限固定为 0600。"""
    _private_write(path, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")


def normalize_url(url: str) -> str:
    """校验并规范化服务端基础 URL（移除末尾斜杠）。"""
    cleaned = (url or "").strip().rstrip("/")
    if not (cleaned.startswith("http://") or cleaned.startswith("https://")):
        raise ApiError(f"url 必须以 http:// 或 https:// 开头，实际为: {url!r}")
    return cleaned


def _resolve_app_key(item: dict[str, Any], override_env: str | None) -> str:
    if override_env:
        val = os.environ.get(override_env, "")
        if not val:
            raise ApiError(f"缺少环境变量 {override_env}")
        return val
    env_name = item.get("app_key_env")
    if env_name:
        val = os.environ.get(env_name, "")
        if not val:
            raise ApiError(f"缺少环境变量 {env_name}")
        return val
    val = item.get("app_key", "")
    if not val:
        raise ApiError("当前连接缺少 app_key 或 app_key_env")
    return str(val)


def resolve_profile(
    cfg: dict[str, Any],
    profile_name: str | None = None,
    *,
    url: str | None = None,
    app_id: str | None = None,
    app_key_env: str | None = None,
    branch: str | None = None,
    encrypt_version: str | None = None,
    verify_tls: bool | None = None,
) -> ResolvedProfile:
    """解析目标连接配置，支持从 profile 加载与命令行参数局部/免配置覆写。"""
    profiles = cfg.get("profiles", {})
    target_name = profile_name or cfg.get("default_profile")
    base_item: dict[str, Any] = {}

    if target_name:
        if target_name not in profiles or not isinstance(profiles[target_name], dict):
            raise ApiError(f"找不到连接配置: {target_name}；请先运行 config list 核对")
        base_item = profiles[target_name]
    elif not (url and app_id and app_key_env):
        raise ApiError("未指定 --profile 且无默认连接；请先 config add/import-tool 或指定 --url/--app-id/--app-key-env")

    final_url = normalize_url(url if url is not None else str(base_item.get("url", "")))
    final_app_id = str(app_id if app_id is not None else base_item.get("app_id", "")).strip()
    if not final_app_id:
        raise ApiError("app_id 不能为空")

    final_app_key = _resolve_app_key(base_item, app_key_env)
    if len(final_app_key) < 18:
        raise ApiError("app_key 长度不足 18 个字符，无法用于 V2.0 AES-128 加密")

    final_branch = branch if branch is not None else base_item.get("default_branch")
    if final_branch is not None:
        final_branch = str(final_branch).strip() or None

    final_ver = str(encrypt_version or base_item.get("encrypt_version") or SUPPORTED_VERSION)
    final_tls = bool(base_item.get("verify_tls", True) if verify_tls is None else verify_tls)

    return ResolvedProfile(
        name=target_name or "<adhoc>",
        url=final_url,
        app_id=final_app_id,
        app_key=final_app_key,
        default_branch=final_branch,
        encrypt_version=final_ver,
        verify_tls=final_tls,
    )


def mask_profile(name: str, item: dict[str, Any], is_default: bool) -> dict[str, Any]:
    """返回脱敏后的连接元数据，绝不输出明文 app_key。"""
    if item.get("app_key_env"):
        key_source = f"env:{item['app_key_env']}"
    elif item.get("app_key"):
        raw = str(item["app_key"])
        tail = raw[-4:] if len(raw) >= 4 else "*" * len(raw)
        key_source = f"inline(len={len(raw)}, ****{tail})"
    else:
        key_source = "missing"

    return {
        "name": name,
        "default": is_default,
        "url": item.get("url", ""),
        "app_id": item.get("app_id", ""),
        "app_key_source": key_source,
        "default_branch": item.get("default_branch"),
        "encrypt_version": item.get("encrypt_version", SUPPORTED_VERSION),
        "verify_tls": item.get("verify_tls", True),
    }


def _decode_zip_name(info: zipfile.ZipInfo) -> str:
    if info.flag_bits & 0x800:
        return info.filename
    try:
        return info.filename.encode("cp437").decode("utf-8")
    except Exception:
        return info.filename


def _read_api_tool_json(source: Path) -> list[dict[str, Any]]:
    source = Path(source).expanduser()
    if not source.exists():
        raise ApiError(f"找不到导入源文件: {source}")

    if source.suffix.lower() == ".zip":
        with zipfile.ZipFile(source, "r") as zf:
            candidates = []
            for info in zf.infolist():
                decoded = _decode_zip_name(info)
                if decoded.startswith("__MACOSX/") or info.is_dir():
                    continue
                if decoded.endswith("config/api_config.json") or decoded.endswith("/api_config.json") or decoded == "api_config.json":
                    candidates.append((decoded, info))
            if not candidates:
                raise ApiError(f"ZIP 中未找到 api_config.json: {source}")
            # 优先选择包含 config/api_config.json 的条目
            candidates.sort(key=lambda item: (0 if "config/api_config.json" in item[0] else 1, len(item[0])))
            raw_text = zf.read(candidates[0][1]).decode("utf-8")
    else:
        raw_text = source.read_text(encoding="utf-8")

    try:
        parsed = json.loads(raw_text)
    except ValueError as exc:
        raise ApiError(f"api_config.json 不是有效 JSON: {exc}") from None

    if not isinstance(parsed, list):
        raise ApiError("api_config.json 顶层必须是 JSON 数组")
    return parsed


def import_api_tool_plus(
    source: Path,
    *,
    only_valid: bool = True,
    prefix: str = "",
) -> tuple[dict[str, dict[str, Any]], list[dict[str, str]]]:
    """从 Api-Tool-Plus 的 api_config.json 或工程 ZIP 中导入连接配置。"""
    items = _read_api_tool_json(source)
    imported: dict[str, dict[str, Any]] = {}
    skipped: list[dict[str, str]] = []

    for idx, entry in enumerate(items):
        if not isinstance(entry, dict):
            skipped.append({"index": str(idx), "name": "", "reason": "非对象条目"})
            continue

        raw_name = str(entry.get("name", "")).strip() or f"imported-{idx + 1}"
        raw_url = str(entry.get("url", "")).strip()
        raw_app_id = str(entry.get("app_id", "")).strip()
        raw_app_key = str(entry.get("app_key", "")).strip()

        if only_valid:
            reason = None
            if not (raw_url.startswith("http://") or raw_url.startswith("https://")):
                reason = "url 非 http(s) 地址"
            elif not raw_app_id:
                reason = "app_id 为空"
            elif len(raw_app_key) < 18:
                reason = "app_key 长度不足 18 位"
            if reason:
                skipped.append({"index": str(idx), "name": raw_name, "reason": reason})
                continue

        base_name = f"{prefix}{raw_name}" if prefix else raw_name
        unique_name = base_name
        suffix = 2
        while unique_name in imported:
            unique_name = f"{base_name}-{suffix}"
            suffix += 1

        imported[unique_name] = {
            "url": raw_url.rstrip("/") if raw_url else "",
            "app_id": raw_app_id,
            "app_key": raw_app_key,
            "encrypt_version": SUPPORTED_VERSION,
            "verify_tls": True,
        }

    return imported, skipped
