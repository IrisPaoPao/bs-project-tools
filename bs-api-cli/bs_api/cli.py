"""bsq-api 命令行入口。"""

import argparse
import base64
import getpass
import json
from pathlib import Path
import sys
from typing import Any

import urllib3

from . import __version__
from .client import ApiClient
from .config import (
    config_path,
    import_api_tool_plus,
    load_config,
    mask_profile,
    normalize_url,
    resolve_profile,
    save_config,
)
from .crypto import (
    ApiError,
    SUPPORTED_VERSION,
    decode_business_message,
    decrypt_response,
    encrypt_request,
)


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("必须是整数") from None
    if parsed <= 0:
        raise argparse.ArgumentTypeError("必须大于 0")
    return parsed


def _load_json_input(file_path: str | None, inline_json: str | None, *, required: bool = True) -> dict[str, Any]:
    if file_path and inline_json is not None:
        raise ApiError("--file 与 --data 不能同时指定")
    if file_path is None and inline_json is None:
        if required:
            raise ApiError("必须通过 -f/--file 或 -d/--data 提供 JSON 参数")
        return {}

    if file_path is not None:
        if file_path == "-":
            raw = sys.stdin.read()
        else:
            p = Path(file_path).expanduser()
            if not p.is_file():
                raise ApiError(f"找不到参数文件: {p}")
            raw = p.read_text(encoding="utf-8")
    else:
        raw = inline_json or ""

    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ApiError(f"输入 JSON 解析失败: {exc}") from None

    if not isinstance(parsed, dict):
        raise ApiError("输入 JSON 顶层必须是对象")
    return parsed


def _read_b64_file(path_str: str) -> str:
    p = Path(path_str).expanduser()
    if not p.is_file():
        raise ApiError(f"找不到文件: {p}")
    return base64.b64encode(p.read_bytes()).decode("ascii")


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _print_table(headers: list[str], rows: list[list[Any]]) -> None:
    str_rows = [["" if v is None else str(v) for v in row] for row in rows]
    widths = [len(h) for h in headers]
    for row in str_rows:
        for i, cell in enumerate(row):
            if i < len(widths):
                widths[i] = max(widths[i], len(cell))
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    print(fmt.format(*headers))
    print(fmt.format(*["-" * w for w in widths]))
    for row in str_rows:
        print(fmt.format(*row))


def _resolve_branch(explicit_branch: str | None, default_branch: str | None, fallback: str | None = None) -> str:
    branch = explicit_branch or default_branch or fallback
    if not branch:
        raise ApiError("未指定分支/类型，请传入 -b/--branch（可先运行 bsq-api types 查询）或配置 default_branch")
    return branch


def _parse_api_template(raw_json: Any) -> Any:
    if isinstance(raw_json, (dict, list)):
        return raw_json
    if isinstance(raw_json, str) and raw_json.strip():
        try:
            return json.loads(raw_json)
        except ValueError:
            return raw_json
    return {}


def build_parser() -> argparse.ArgumentParser:
    # base_common 存放 config 与业务命令共用的全局参数；api_common 追加临时覆写连接参数，避免与 config add 冲突
    base_common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    base_common.add_argument("--config", help="私有 JSON 配置路径，默认 BS_API_CONFIG 或 ~/.config/bsq-api/config.json")
    base_common.add_argument("-p", "--profile", help="连接别名")
    base_common.add_argument("--timeout", type=_positive_int, help="HTTP 超时秒数，默认 30")
    base_common.add_argument("-o", "--output", choices=["json", "table"], help="输出格式（部分列表命令支持 table）")

    api_common = argparse.ArgumentParser(add_help=False, parents=[base_common], argument_default=argparse.SUPPRESS)
    api_common.add_argument("--url", help="临时覆盖服务端基础 URL")
    api_common.add_argument("--app-id", help="临时覆盖 app_id")
    api_common.add_argument("--app-key-env", help="指定读取 app_key 的环境变量名")
    api_common.add_argument("--no-verify-tls", action="store_true", help="跳过 HTTPS 证书校验")

    root = argparse.ArgumentParser(
        prog="bsq-api",
        parents=[api_common],
        description="博思开放平台 / 行业应用 V2.0 加密接口与电子凭证 CLI",
    )
    root.add_argument("--version", action="version", version=__version__)
    sub = root.add_subparsers(dest="command", required=True)

    def add_cmd(
        name: str,
        help_text: str,
        parent: Any = sub,
        *,
        common_parent: argparse.ArgumentParser = api_common,
    ) -> argparse.ArgumentParser:
        return parent.add_parser(name, parents=[common_parent], help=help_text)

    # 1. config
    cfg = add_cmd("config", "管理私有多连接配置", common_parent=base_common)
    cfg_sub = cfg.add_subparsers(dest="config_command", required=True)
    add_cmd("list", "列出连接元数据（app_key 自动脱敏）", cfg_sub, common_parent=base_common)

    cfg_add = add_cmd("add", "新增或更新连接（不提供明文 --app-key 参数）", cfg_sub, common_parent=base_common)
    cfg_add.add_argument("name", help="连接别名")
    cfg_add.add_argument("--url", required=True, help="服务端基础 URL")
    cfg_add.add_argument("--app-id", required=True, help="应用 app_id")
    key_grp = cfg_add.add_mutually_exclusive_group()
    key_grp.add_argument("--app-key-env", help="保存读取 app_key 的环境变量名")
    key_grp.add_argument("--app-key-stdin", action="store_true", help="从标准输入读取 app_key")
    cfg_add.add_argument("-b", "--branch", help="默认分支/类型，如 VOUCHER / COMMON")
    cfg_add.add_argument("--api-version", default=SUPPORTED_VERSION, help="默认加密版本，默认 2.0")
    cfg_add.add_argument("--no-verify-tls", action="store_true", help="保存为跳过 TLS 校验")
    cfg_add.add_argument("--default", action="store_true", help="设为默认连接")

    cfg_use = add_cmd("use", "切换默认连接", cfg_sub, common_parent=base_common)
    cfg_use.add_argument("name")

    cfg_rm = add_cmd("remove", "删除指定连接", cfg_sub, common_parent=base_common)
    cfg_rm.add_argument("name")

    cfg_imp = add_cmd("import-tool", "从 Api-Tool-Plus 的 api_config.json 或工程 ZIP 导入连接", cfg_sub, common_parent=base_common)
    cfg_imp.add_argument("source", help="api_config.json 或 PythonProject.zip 路径")
    cfg_imp.add_argument("--include-invalid", action="store_true", help="包含无效调试项（默认自动过滤）")
    cfg_imp.add_argument("--prefix", default="", help="导入连接名前缀")
    cfg_imp.add_argument("--default-first", action="store_true", help="将首个有效导入项设为默认连接")

    # 2. 元数据发现
    add_cmd("types", "获取分支/类型列表（getTypeList）")
    add_cmd("versions", "获取版本列表（getVersionList）")

    apis_cmd = add_cmd("apis", "获取接口清单（getAPIList）")
    apis_cmd.add_argument("-b", "--branch", help="分支/类型，如 VOUCHER / COMMON")
    apis_cmd.add_argument("--api-version", help="加密版本，默认取连接配置（2.0）")
    apis_cmd.add_argument("--search", help="按名称/方法/描述关键字过滤（大小写不敏感）")
    apis_cmd.add_argument("--with-template", action="store_true", help="输出包含标准入参 JSON 模板")
    apis_cmd.add_argument("--debug-inner", action="store_true", help="对应 debugInnerAPI=true")
    apis_cmd.add_argument("--third-mode", action="store_true", help="对应 thirdMode=true")

    tpl_cmd = add_cmd("template", "提取指定接口的标准入参 JSON 模板")
    tpl_cmd.add_argument("method", help="接口方法名，如 invoiceBusVoucher")
    tpl_cmd.add_argument("-b", "--branch", help="分支/类型")
    tpl_cmd.add_argument("--api-version", help="加密版本，默认 2.0")
    tpl_cmd.add_argument("--name", help="存在同名 method 时按接口中文名精确筛选")
    tpl_cmd.add_argument("--save-to", help="将模板保存到指定 JSON 文件")

    # 3. 通用调用
    call_cmd = add_cmd("call", "调用任意行业接口 POST /api/{branch}/{method}")
    call_cmd.add_argument("method", help="服务标识，如 invoiceBusVoucher")
    call_cmd.add_argument("-b", "--branch", help="分支/类型，如 VOUCHER / COMMON")
    call_cmd.add_argument("-f", "--file", help="业务 JSON 参数文件路径（- 表示从 stdin 读取）")
    call_cmd.add_argument("-d", "--data", help="内联业务 JSON 参数字符串")
    call_cmd.add_argument("--api-version", help="加密版本，默认 2.0")
    call_cmd.add_argument("--dry-run", action="store_true", help="仅构造加密请求信封与目标 URL，不发起网络请求")
    call_cmd.add_argument("--raw-message", action="store_true", help="保留原始 message，不自动解码内层 Base64/JSON")
    call_cmd.add_argument("--show-envelope", action="store_true", help="在输出中附带加解密信封原文")
    call_cmd.add_argument("--save-dir", help="将响应中的 voucherFile/voucherXml Base64 自动落盘到此目录")
    call_cmd.add_argument("--file-prefix", help="落盘文件名前缀（默认使用 method）")
    call_cmd.add_argument("--show-binary", action="store_true", help="强制输出大段 Base64 字段原文")

    # 4. 电子凭证快捷命令
    vch = add_cmd("voucher", "电子凭证规范 V1.0.5 快捷命令（默认分支 VOUCHER）")
    vch_sub = vch.add_subparsers(dest="voucher_command", required=True)

    v_issue = add_cmd("issue", "凭证开具（默认 invoiceBusVoucher）", vch_sub)
    v_issue.add_argument("-b", "--branch", help="分支/类型，默认优先连接 default_branch，否则 VOUCHER")
    v_issue.add_argument("--method", default="invoiceBusVoucher", help="开具服务标识，默认 invoiceBusVoucher")
    v_issue.add_argument("-f", "--file", help="业务 JSON 参数文件路径（- 表示 stdin）")
    v_issue.add_argument("-d", "--data", help="内联业务 JSON 参数字符串")
    v_issue.add_argument("--bus-no", help="覆写或补充 busNo")
    v_issue.add_argument("--bus-datetime", help="覆写或补充 busDateTime")
    v_issue.add_argument("--voucher-bus-type", help="覆写或补充 voucherBusType")
    v_issue.add_argument("--file-pdf", help="读取本地 PDF 并 Base64 写入 fileContent")
    v_issue.add_argument("--attach-zip", help="读取本地 ZIP 并 Base64 写入 attachFolderFile")
    v_issue.add_argument("--api-version", help="加密版本，默认 2.0")
    v_issue.add_argument("--dry-run", action="store_true", help="仅预演，不发送请求")
    v_issue.add_argument("--raw-message", action="store_true", help="不自动解码响应 message")
    v_issue.add_argument("--show-envelope", action="store_true", help="附带加解密信封")

    v_query = add_cmd("query", "凭证查询（queryVoucherByBusNo / queryVoucherByCode）", vch_sub)
    v_query.add_argument("-b", "--branch", help="分支/类型，默认优先连接 default_branch，否则 VOUCHER")
    v_qgrp = v_query.add_mutually_exclusive_group(required=True)
    v_qgrp.add_argument("--bus-no", help="按业务流水号查询（queryVoucherByBusNo）")
    v_qgrp.add_argument("--voucher-code", help="按凭证编号查询（queryVoucherByCode）")
    v_query.add_argument("--api-version", help="加密版本，默认 2.0")
    v_query.add_argument("--dry-run", action="store_true", help="仅预演，不发送请求")
    v_query.add_argument("--raw-message", action="store_true", help="不自动解码响应 message")
    v_query.add_argument("--show-envelope", action="store_true", help="附带加解密信封")

    v_wo = add_cmd("writeoff", "凭证作废（writeOffVoucherByCode）", vch_sub)
    v_wo.add_argument("-b", "--branch", help="分支/类型，默认优先连接 default_branch，否则 VOUCHER")
    v_wo.add_argument("--voucher-code", required=True, help="凭证编号")
    v_wo.add_argument("--operator", required=True, help="经办人")
    v_wo.add_argument("--reason", required=True, help="作废原因")
    v_wo.add_argument("--api-version", help="加密版本，默认 2.0")
    v_wo.add_argument("--dry-run", action="store_true", help="仅预演，不发送请求")
    v_wo.add_argument("--raw-message", action="store_true", help="不自动解码响应 message")
    v_wo.add_argument("--show-envelope", action="store_true", help="附带加解密信封")

    v_dl = add_cmd("download", "凭证下载（downloadVoucherByCode）", vch_sub)
    v_dl.add_argument("-b", "--branch", help="分支/类型，默认优先连接 default_branch，否则 VOUCHER")
    v_dl.add_argument("--voucher-code", required=True, help="凭证编号")
    v_dl.add_argument("--save-dir", help="将解码后的 PDF/XML 落盘到此目录")
    v_dl.add_argument("--file-prefix", help="落盘文件名前缀，默认使用 voucher-code")
    v_dl.add_argument("--show-binary", action="store_true", help="输出原始 Base64 字段")
    v_dl.add_argument("--api-version", help="加密版本，默认 2.0")
    v_dl.add_argument("--dry-run", action="store_true", help="仅预演，不发送请求")
    v_dl.add_argument("--raw-message", action="store_true", help="不自动解码响应 message")
    v_dl.add_argument("--show-envelope", action="store_true", help="附带加解密信封")

    # 5. 离线加解密调试
    crp = add_cmd("crypto", "离线 V2.0 报文加解密工具")
    crp_sub = crp.add_subparsers(dest="crypto_command", required=True)

    c_enc = add_cmd("encrypt", "离线加密业务 JSON 为 V2.0 信封", crp_sub)
    c_enc.add_argument("-f", "--file", help="业务 JSON 文件（- 表示 stdin）")
    c_enc.add_argument("-d", "--data", help="内联业务 JSON 字符串")
    c_enc.add_argument("--api-version", default=SUPPORTED_VERSION, help="加密版本，默认 2.0")
    c_enc.add_argument("--noise", help="可选指定 32 位随机串，用于确定性验签对比")

    c_dec = add_cmd("decrypt", "离线验签并解密 V2.0 信封", crp_sub)
    c_dec.add_argument("-f", "--file", help="信封 JSON 文件（- 表示 stdin）")
    c_dec.add_argument("-d", "--data", help="内联信封 JSON 字符串")
    c_dec.add_argument("--api-version", default=SUPPORTED_VERSION, help="加密版本，默认 2.0")
    c_dec.add_argument("--raw-message", action="store_true", help="不自动解码内层 Base64/JSON message")

    return root


def _handle_config(args: argparse.Namespace, cfg_file: Path) -> int:
    cfg = load_config(cfg_file)
    profiles = cfg["profiles"]
    subcmd = args.config_command

    if subcmd == "list":
        default_name = cfg.get("default_profile")
        items = [mask_profile(name, item, name == default_name) for name, item in profiles.items()]
        if getattr(args, "output", "json") == "table":
            rows = [
                [
                    "*" if item["default"] else "",
                    item["name"],
                    item["url"],
                    item["app_id"],
                    item["default_branch"] or "-",
                    item["app_key_source"],
                ]
                for item in items
            ]
            _print_table(["DEFAULT", "NAME", "URL", "APP_ID", "BRANCH", "APP_KEY"], rows)
        else:
            _print_json({"config_path": str(cfg_file), "default_profile": default_name, "profiles": items})
        return 0

    if subcmd == "add":
        name = args.name.strip()
        if not name:
            raise ApiError("连接名不能为空")
        existing = dict(profiles.get(name, {}))
        entry: dict[str, Any] = {
            "url": normalize_url(args.url),
            "app_id": args.app_id.strip(),
            "encrypt_version": str(args.api_version),
            "verify_tls": False if getattr(args, "no_verify_tls", False) else existing.get("verify_tls", True),
        }
        if not entry["app_id"]:
            raise ApiError("app_id 不能为空")

        if getattr(args, "branch", None):
            entry["default_branch"] = args.branch.strip()
        elif "default_branch" in existing:
            entry["default_branch"] = existing["default_branch"]

        if getattr(args, "app_key_env", None):
            entry["app_key_env"] = args.app_key_env.strip()
        elif getattr(args, "app_key_stdin", False):
            raw_key = sys.stdin.readline().strip()
            if len(raw_key) < 18:
                raise ApiError("输入的 app_key 长度不足 18 个字符")
            entry["app_key"] = raw_key
        elif name in profiles and ("app_key" in existing or "app_key_env" in existing):
            if "app_key_env" in existing:
                entry["app_key_env"] = existing["app_key_env"]
            if "app_key" in existing:
                entry["app_key"] = existing["app_key"]
        elif sys.stdin.isatty():
            raw_key = getpass.getpass("请输入 app_key（无回显）: ").strip()
            if len(raw_key) < 18:
                raise ApiError("输入的 app_key 长度不足 18 个字符")
            entry["app_key"] = raw_key
        else:
            raise ApiError("新建连接请指定 --app-key-env 或 --app-key-stdin")

        profiles[name] = entry
        if getattr(args, "default", False) or not cfg.get("default_profile"):
            cfg["default_profile"] = name
        save_config(cfg_file, cfg)
        _print_json({"saved": mask_profile(name, entry, cfg.get("default_profile") == name), "config_path": str(cfg_file)})
        return 0

    if subcmd == "use":
        if args.name not in profiles:
            raise ApiError(f"连接不存在: {args.name}")
        cfg["default_profile"] = args.name
        save_config(cfg_file, cfg)
        _print_json({"default_profile": args.name, "config_path": str(cfg_file)})
        return 0

    if subcmd == "remove":
        if args.name not in profiles:
            raise ApiError(f"连接不存在: {args.name}")
        del profiles[args.name]
        if cfg.get("default_profile") == args.name:
            cfg["default_profile"] = None
        save_config(cfg_file, cfg)
        _print_json({"removed": args.name, "default_profile": cfg.get("default_profile"), "config_path": str(cfg_file)})
        return 0

    if subcmd == "import-tool":
        imported, skipped = import_api_tool_plus(
            Path(args.source),
            only_valid=not getattr(args, "include_invalid", False),
            prefix=getattr(args, "prefix", ""),
        )
        for name, item in imported.items():
            profiles[name] = item
        if imported and (getattr(args, "default_first", False) or not cfg.get("default_profile")):
            cfg["default_profile"] = next(iter(imported))
        save_config(cfg_file, cfg)
        _print_json(
            {
                "config_path": str(cfg_file),
                "imported_count": len(imported),
                "imported": [mask_profile(n, v, cfg.get("default_profile") == n) for n, v in imported.items()],
                "skipped_count": len(skipped),
                "skipped": skipped,
                "default_profile": cfg.get("default_profile"),
            }
        )
        return 0

    raise ApiError(f"未知 config 子命令: {subcmd}")


def _make_client(args: argparse.Namespace, cfg_file: Path) -> tuple[ApiClient, Any]:
    cfg = load_config(cfg_file)
    profile = resolve_profile(
        cfg,
        profile_name=getattr(args, "profile", None),
        url=getattr(args, "url", None),
        app_id=getattr(args, "app_id", None),
        app_key_env=getattr(args, "app_key_env", None),
        branch=getattr(args, "branch", None),
        encrypt_version=getattr(args, "api_version", None),
        verify_tls=False if getattr(args, "no_verify_tls", False) else None,
    )
    if not profile.verify_tls:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    timeout = getattr(args, "timeout", 30)
    return ApiClient(profile, timeout=timeout), profile


def run(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg_file = config_path(getattr(args, "config", None))
    cmd = args.command

    if cmd == "config":
        return _handle_config(args, cfg_file)

    client, profile = _make_client(args, cfg_file)

    if cmd == "types":
        types = client.get_type_list()
        if getattr(args, "output", "json") == "table":
            _print_table(["TYPE"], [[t] for t in types])
        else:
            _print_json({"profile": profile.name, "types": types})
        return 0

    if cmd == "versions":
        versions = client.get_version_list()
        if getattr(args, "output", "json") == "table":
            _print_table(["VERSION"], [[v] for v in versions])
        else:
            _print_json({"profile": profile.name, "versions": versions})
        return 0

    if cmd == "apis":
        branch = _resolve_branch(getattr(args, "branch", None), profile.default_branch)
        ver = getattr(args, "api_version", None) or profile.encrypt_version
        items = client.get_api_list(
            branch,
            api_version=ver,
            debug_inner=getattr(args, "debug_inner", False),
            third_mode=getattr(args, "third_mode", False),
        )
        kw = (getattr(args, "search", None) or "").strip().lower()
        if kw:
            items = [
                a
                for a in items
                if kw in str(a.get("name", "")).lower()
                or kw in str(a.get("method", "")).lower()
                or kw in str(a.get("desc", "")).lower()
                or kw in str(a.get("path", "")).lower()
            ]

        if getattr(args, "output", "json") == "table":
            rows = [
                [a.get("method", ""), a.get("name", ""), a.get("branch", branch), a.get("desc", "")]
                for a in items
            ]
            _print_table(["METHOD", "NAME", "BRANCH", "DESC"], rows)
        else:
            formatted = []
            include_tpl = getattr(args, "with_template", False)
            for a in items:
                row = {
                    "name": a.get("name"),
                    "method": a.get("method"),
                    "branch": a.get("branch") or branch,
                    "path": a.get("path"),
                    "desc": a.get("desc"),
                }
                if include_tpl:
                    row["template"] = _parse_api_template(a.get("json"))
                formatted.append(row)
            _print_json({"profile": profile.name, "branch": branch, "version": ver, "count": len(formatted), "apis": formatted})
        return 0

    if cmd == "template":
        branch = _resolve_branch(getattr(args, "branch", None), profile.default_branch)
        ver = getattr(args, "api_version", None) or profile.encrypt_version
        items = client.get_api_list(branch, api_version=ver)
        matches = [a for a in items if str(a.get("method", "")) == args.method]
        if getattr(args, "name", None):
            matches = [a for a in matches if str(a.get("name", "")) == args.name]
        if not matches:
            raise ApiError(f"在分支 {branch} 下未找到 method={args.method} 的接口")
        if len(matches) > 1:
            names = [str(m.get("name", "")) for m in matches]
            raise ApiError(f"匹配到多个同名 method={args.method}，请通过 --name 指定其一: {names}")

        chosen = matches[0]
        tpl = _parse_api_template(chosen.get("json"))
        if getattr(args, "save_to", None):
            target = Path(args.save_to).expanduser()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(tpl, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            _print_json(
                {
                    "method": chosen.get("method"),
                    "name": chosen.get("name"),
                    "branch": chosen.get("branch") or branch,
                    "saved_to": str(target.resolve()),
                }
            )
        else:
            _print_json(tpl)
        return 0

    if cmd == "call":
        branch = _resolve_branch(getattr(args, "branch", None), profile.default_branch)
        payload = _load_json_input(getattr(args, "file", None), getattr(args, "data", None))
        res = client.call(
            args.method,
            branch,
            payload,
            api_version=getattr(args, "api_version", None),
            dry_run=getattr(args, "dry_run", False),
            decode_message=not getattr(args, "raw_message", False),
            save_dir=Path(args.save_dir) if getattr(args, "save_dir", None) else None,
            file_prefix=getattr(args, "file_prefix", None),
            show_binary=getattr(args, "show_binary", False),
            show_envelope=getattr(args, "show_envelope", False),
        )
        _print_json(res)
        return 0 if (res.get("dry_run") or res.get("ok")) else 2

    if cmd == "voucher":
        vcmd = args.voucher_command
        branch = _resolve_branch(getattr(args, "branch", None), profile.default_branch, fallback="VOUCHER")
        common_opts = {
            "api_version": getattr(args, "api_version", None),
            "dry_run": getattr(args, "dry_run", False),
            "decode_message": not getattr(args, "raw_message", False),
            "show_envelope": getattr(args, "show_envelope", False),
        }

        if vcmd == "issue":
            has_input = getattr(args, "file", None) is not None or getattr(args, "data", None) is not None
            payload = _load_json_input(getattr(args, "file", None), getattr(args, "data", None), required=not has_input)
            if getattr(args, "bus_no", None):
                payload["busNo"] = args.bus_no
            if getattr(args, "bus_datetime", None):
                payload["busDateTime"] = args.bus_datetime
            if getattr(args, "voucher_bus_type", None):
                payload["voucherBusType"] = args.voucher_bus_type
            if getattr(args, "file_pdf", None):
                payload["fileContent"] = _read_b64_file(args.file_pdf)
            if getattr(args, "attach_zip", None):
                payload["attachFolderFile"] = _read_b64_file(args.attach_zip)
            res = client.call(args.method, branch, payload, **common_opts)
        elif vcmd == "query":
            if getattr(args, "bus_no", None):
                method_name = "queryVoucherByBusNo"
                payload = {"busNo": args.bus_no}
            else:
                method_name = "queryVoucherByCode"
                payload = {"voucherCode": args.voucher_code}
            res = client.call(method_name, branch, payload, **common_opts)
        elif vcmd == "writeoff":
            payload = {
                "voucherCode": args.voucher_code,
                "operator": args.operator,
                "reason": args.reason,
            }
            res = client.call("writeOffVoucherByCode", branch, payload, **common_opts)
        elif vcmd == "download":
            payload = {"voucherCode": args.voucher_code}
            res = client.call(
                "downloadVoucherByCode",
                branch,
                payload,
                save_dir=Path(args.save_dir) if getattr(args, "save_dir", None) else None,
                file_prefix=getattr(args, "file_prefix", None) or args.voucher_code,
                show_binary=getattr(args, "show_binary", False),
                **common_opts,
            )
        else:
            raise ApiError(f"未知 voucher 子命令: {vcmd}")

        _print_json(res)
        return 0 if (res.get("dry_run") or res.get("ok")) else 2

    if cmd == "crypto":
        ccmd = args.crypto_command
        payload = _load_json_input(getattr(args, "file", None), getattr(args, "data", None))
        ver = getattr(args, "api_version", None) or profile.encrypt_version
        if ccmd == "encrypt":
            out = encrypt_request(
                profile.app_id,
                profile.app_key,
                payload,
                version=ver,
                noise=getattr(args, "noise", None),
            )
            _print_json(out)
            return 0
        if ccmd == "decrypt":
            decrypted = decrypt_response(profile.app_id, profile.app_key, payload, version=ver)
            if not getattr(args, "raw_message", False):
                decrypted, _ = decode_business_message(decrypted)
            _print_json(decrypted)
            return 0
        raise ApiError(f"未知 crypto 子命令: {ccmd}")

    raise ApiError(f"未知命令: {cmd}")


def main(argv: list[str] | None = None) -> int:
    try:
        return run(argv)
    except ApiError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(json.dumps({"error": "操作已中断"}, ensure_ascii=False), file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
