#!/usr/bin/env python3
import argparse
from datetime import datetime, timedelta, timezone
import getpass
import http.cookiejar
import json
import os
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import (
    HTTPRedirectHandler, HTTPCookieProcessor, Request, build_opener,
)

from .profiles import ProfileError, add_profile, config_directory, list_profiles, load_profile


LABEL_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
STREAM_FIELDS = {"app", "service_name", "namespace", "job", "pod", "container"}
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
SECRET_FIELD = re.compile(
    r'''(?i)(["']?(?:password|passwd|pwd|(?:refresh|access)[_-]?token|token|'''
    r'''authorization|cookie|app[_-]?key|api[_-]?key|secret|'''
    r'''sms(?:code)?|veri(?:fy)?code|account(?:No)?|tax[_-]?payer[_-]?no|'''
    r'''验证码|密码|纳税人识别号)["']?\s*[:=]\s*)'''
    r'''(?:Bearer\s+[^\s,;)\]}]+|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;)\]}]+)'''
)
URL_QUERY = re.compile(r'''(https?://[^\s"'<>?]+)\?[^\s"'<>]+''')


class QueryError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def grafana_url(value):
    parts = urlsplit(value)
    if (
        parts.scheme != "https" or not parts.hostname or parts.username
        or parts.password or parts.query or parts.fragment
    ):
        raise QueryError("Grafana 地址必须使用 HTTPS，且不含凭据、查询参数或片段")
    return value.rstrip("/")


class Grafana:
    def __init__(self, url, user):
        self.url = grafana_url(url)
        self.headers = {"Accept": "application/json"}
        self.http = build_opener(NoRedirect(), HTTPCookieProcessor(http.cookiejar.CookieJar()))
        if user:
            if not sys.stdin.isatty():
                raise QueryError("--user 需要交互式终端输密码")
            password = getpass.getpass("Grafana 密码（不回显）：")
            self.request("/login", payload={"user": user, "password": password})
        else:
            token = os.environ.get("GRAFANA_TOKEN")
            if not token:
                raise QueryError("请从私有环境注入 GRAFANA_TOKEN，或用 --user 在终端登录")
            if not re.fullmatch(r"[!-~]+", token):
                raise QueryError("GRAFANA_TOKEN 含无效字符")
            self.headers["Authorization"] = f"Bearer {token}"

    def request(self, path, *, params=None, payload=None):
        url = self.url + path
        if params:
            url += "?" + urlencode(params)
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = self.headers.copy()
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = Request(url, data=body, headers=headers)
        try:
            with self.http.open(req, timeout=20) as response:
                data = response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError as error:
            content = error.read(32768).decode("utf-8", errors="replace").lower()
            detail = ""
            if error.code == 403 and ("waf拦截" in content or "腾讯云waf" in content):
                detail = "（WAF 拦截）"
            raise QueryError(f"{path} 返回 HTTP {error.code}{detail}") from None
        except (URLError, TimeoutError):
            raise QueryError(f"{path} 请求失败，请检查网络、证书或超时") from None
        if len(data) > MAX_RESPONSE_BYTES:
            raise QueryError("响应过大，请缩小范围或减少行数")
        try:
            return json.loads(data)
        except (UnicodeError, ValueError):
            raise QueryError(f"{path} 返回了非 JSON 响应") from None

    def datasource(self, name, kind):
        sources = self.request("/api/datasources")
        matches = [item for item in sources if item["name"] == name and item["type"] == kind]
        if len(matches) != 1 or not matches[0].get("uid"):
            raise QueryError(f"当前组织无法唯一确认 {kind} 数据源“{name}”")
        return matches[0]


def rfc3339(text):
    try:
        if "T" not in text:
            raise ValueError
        point = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if point.utcoffset() is None:
            raise ValueError
        return point
    except ValueError:
        raise argparse.ArgumentTypeError("时间须为带时区的 RFC3339，例如 2026-12-03T17:14:39+08:00")


def unix_ns(point):
    elapsed = point - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return ((elapsed.days * 86400 + elapsed.seconds) * 1000000 + elapsed.microseconds) * 1000


def duration(text):
    match = re.fullmatch(r"([1-9][0-9]*)([mhd])", text)
    if not match:
        raise argparse.ArgumentTypeError("时间跨度须使用正整数及 m、h 或 d，例如 30m")
    units = {"m": 60, "h": 3600, "d": 86400}
    try:
        return timedelta(seconds=int(match[1]) * units[match[2]])
    except (OverflowError, ValueError):
        raise argparse.ArgumentTypeError("时间跨度超出支持范围") from None


def query_window(args, now):
    if args.start is not None or args.end is not None:
        if args.start is None or args.end is None or args.since is not None:
            raise QueryError("--start 和 --end 须同时提供，与 --since 二选一")
        if args.start >= args.end:
            raise QueryError("开始时间必须早于结束时间")
        return args.start, args.end
    try:
        return now - (args.since or timedelta(minutes=30)), now
    except OverflowError:
        raise QueryError("开始时间超出支持范围") from None


def count_limit(value):
    number = int(value)
    if not 1 <= number <= 200:
        raise argparse.ArgumentTypeError("行数上限须为 1 至 200")
    return number


def label_name(value):
    if not LABEL_NAME.fullmatch(value):
        raise argparse.ArgumentTypeError("标签名只能包含字母、数字和下划线，且不能以数字开头")
    return value


def label_pair(text):
    key, separator, value = text.partition("=")
    if not separator or not value:
        raise argparse.ArgumentTypeError("日志标签须使用 KEY=VALUE，且值不能为空")
    return label_name(key), value


def service_alias(text):
    key, separator, value = text.partition("=")
    if not separator or not key.strip() or not value.strip():
        raise argparse.ArgumentTypeError("服务映射须使用 简称=实际标签值")
    return key.strip().casefold(), value.strip()


def log_expression(labels, contains):
    selectors = [f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in labels]
    filters = [f" |= {json.dumps(value, ensure_ascii=False)}" for value in contains]
    return "{" + ",".join(selectors) + "}" + "".join(filters)


def redact(line):
    line = SECRET_FIELD.sub(r"\1[已隐藏]", line)
    line = URL_QUERY.sub(r"\1?[已隐藏]", line)
    return line if len(line) <= 1500 else line[:1500] + "…"


def loki_path(api, uid):
    uid = uid or api.datasource("Loki", "loki")["uid"]
    return "/api/datasources/proxy/uid/" + quote(uid, safe="") + "/loki/api/v1"


def loki_labels(api, path, params, label):
    endpoint = f"/label/{label}/values" if label else "/labels"
    response = api.request(path + endpoint, params=params)
    if response.get("status") != "success":
        raise QueryError("Loki 未返回成功的标签结果")
    return response.get("data") or []


def resolve_service(api, path, params, profile, service):
    key = label_name(profile.get("service_label", "app"))
    name = service.strip().casefold()
    if not name:
        raise QueryError("--service 不能为空")
    alias = profile.get("service_aliases", {}).get(name)
    if alias:
        return key, alias
    values = loki_labels(api, path, params, key)
    exact = [value for value in values if value.casefold() == name]
    if len(exact) == 1:
        return key, exact[0]
    pattern = re.compile(r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])")
    matches = sorted(value for value in values if pattern.search(value.casefold()))
    if len(matches) == 1:
        return key, matches[0]
    if matches:
        raise QueryError(f"服务“{service}”有多个匹配：{', '.join(matches[:10])}。请指定完整服务名")
    raise QueryError(f"时间范围内没有找到服务“{service}”的 {key} 标签值")


def query_loki(api, args, profile, start, end):
    path = loki_path(api, args.loki_uid or profile.get("loki_uid"))
    params = {"start": str(unix_ns(start)), "end": str(unix_ns(end))}
    result = {"start": start.isoformat(), "end": end.isoformat()}
    if args.command == "labels":
        result["values"] = loki_labels(api, path, params, args.label)
        return result
    selectors = list(args.label)
    if args.service:
        service = resolve_service(api, path, params, profile, args.service)
        if any(key == service[0] for key, _ in selectors):
            raise QueryError("--service 与相同键的 --label 只能使用一个")
        selectors.append(service)
    params.update(query=log_expression(selectors, args.contains), limit=args.limit, direction="forward")
    response = api.request(path + "/query_range", params=params)
    if response.get("status") != "success" or response["data"].get("resultType") != "streams":
        raise QueryError("Loki 未返回成功的日志流")
    entries = []
    for stream in response["data"]["result"]:
        labels = {key: value for key, value in stream["stream"].items() if key in STREAM_FIELDS}
        for timestamp, line in stream["values"]:
            second, nanosecond = divmod(int(timestamp), 10**9)
            point = datetime.fromtimestamp(second, start.tzinfo).replace(microsecond=nanosecond // 1000)
            entries.append((int(timestamp), {
                "time": point.isoformat(timespec="milliseconds"),
                "labels": labels,
                "message": redact(line),
            }))
    entries.sort(key=lambda entry: entry[0])
    result.update(
        selectors=dict(selectors), rows=[row for _, row in entries],
        returned=len(entries), limit_reached=len(entries) >= args.limit,
    )
    return result


def agency_keyword(keyword):
    keyword = keyword.strip()
    if not keyword or len(keyword) > 120 or any(ord(char) < 32 or char == "\\" for char in keyword):
        raise argparse.ArgumentTypeError("单位名称关键词须为 1 至 120 个字符，不能含反斜杠或控制字符")
    return keyword


def agency_sql(keyword, limit):
    escape = any(char in keyword for char in "!%_")
    if escape:
        keyword = keyword.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    keyword = keyword.replace("'", "''")
    condition = f"agency_name LIKE '%{keyword}%'"
    if escape:
        condition += " ESCAPE '!'"
    return f"SELECT agency_name FROM tax_base_agency WHERE {condition} ORDER BY agency_name LIMIT {limit + 1}"


def query_agencies(api, args, profile):
    if args.datasource or args.schema:
        datasource, expected_schema = args.datasource, args.schema
    else:
        datasource, expected_schema = profile.get("mysql_datasource"), profile.get("mysql_schema")
    if not datasource or not expected_schema:
        raise QueryError("请在连接配置指定 MySQL 数据源和库名，或同时传 --datasource 和 --schema")
    source = api.datasource(datasource, "mysql")
    schema = source.get("database") or source.get("jsonData", {}).get("database")
    if schema != expected_schema:
        raise QueryError(f"MySQL 数据源“{datasource}”未配置为已确认的库名")
    payload = {"from": "now-5m", "to": "now", "queries": [{
        "refId": "A",
        "datasource": {"uid": source["uid"], "type": "mysql"},
        "datasourceId": source["id"],
        "format": "table",
        "rawSql": agency_sql(args.name, args.limit),
        "intervalMs": 1000,
        "maxDataPoints": args.limit + 1,
    }]}
    result = api.request("/api/ds/query", payload=payload)["results"]["A"]
    if result.get("error") or result.get("status", 200) >= 400:
        raise QueryError("Grafana MySQL 数据源执行查询失败")
    frames = result["frames"]
    names = []
    # Grafana 9.5.8 的 MySQL 空结果返回成功状态和空 frames。
    if frames != []:
        if len(frames) != 1 or [field["name"] for field in frames[0]["schema"]["fields"]] != ["agency_name"]:
            raise QueryError("Grafana 未返回预期的单位名称列")
        names, = frames[0]["data"]["values"]
    return {
        "datasource": datasource, "schema": schema, "table": "tax_base_agency",
        "returned": min(len(names), args.limit),
        "truncated": len(names) > args.limit, "names": names[:args.limit],
    }


def manage_config(args, directory):
    if args.config_command == "list":
        return {"profiles": list_profiles(directory)}
    if bool(args.mysql_datasource) != bool(args.mysql_schema):
        raise ProfileError("--mysql-datasource 和 --mysql-schema 须同时提供")
    aliases = dict(args.service_alias)
    if len(aliases) != len(args.service_alias):
        raise ProfileError("同一服务简称只能配置一次")
    profile = {
        "url": grafana_url(args.profile_url),
        "service_label": args.service_label,
        "service_aliases": aliases,
        "loki_uid": args.profile_loki_uid,
        "mysql_datasource": args.mysql_datasource,
        "mysql_schema": args.mysql_schema,
    }
    add_profile(directory, args.name, profile)
    return {"profile": args.name}


def main():
    parser = argparse.ArgumentParser(description="通过 Grafana 查询 Loki 日志与单位名称")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("-p", "--profile", help="已确认的 Grafana 连接配置")
    target.add_argument("--url", help="Grafana HTTPS 基地址，保留 /grafana 子路径")
    parser.add_argument("--config-dir", help="配置目录，默认 BS_GRAFANA_CONFIG_DIR 或 ~/.config/bsq-grafana")
    parser.add_argument("--user", help="使用既有 Grafana 账号交互登录；省略时读取 GRAFANA_TOKEN")
    parser.add_argument("--loki-uid", help="已核对的 Loki 数据源 UID")
    commands = parser.add_subparsers(dest="command", required=True)
    config = commands.add_parser("config", help="添加或列出连接配置")
    config_commands = config.add_subparsers(dest="config_command", required=True)
    config_commands.add_parser("list", help="查看已配置的连接名称")
    add = config_commands.add_parser("add", help="新增连接配置")
    add.add_argument("name")
    add.add_argument("--url", dest="profile_url", required=True)
    add.add_argument("--loki-uid", dest="profile_loki_uid")
    add.add_argument("--service-label", type=label_name, default="app")
    add.add_argument("--service-alias", type=service_alias, action="append", default=[])
    add.add_argument("--mysql-datasource")
    add.add_argument("--mysql-schema")
    labels = commands.add_parser("labels", help="列出 Loki 标签或指定标签的值")
    labels.add_argument("--label", type=label_name)
    logs = commands.add_parser("logs", help="按标签及文本筛选日志")
    logs.add_argument("--service", help="完整服务名或配置中的服务简称")
    logs.add_argument("--label", type=label_pair, action="append", default=[])
    logs.add_argument("--contains", action="append", default=[])
    logs.add_argument("--limit", type=count_limit, default=50)
    for command in (labels, logs):
        command.add_argument("--start", type=rfc3339)
        command.add_argument("--end", type=rfc3339)
        command.add_argument("--since", type=duration, help="时间跨度，例如 30m；未提供时间时使用最近 30 分钟")
    agencies = commands.add_parser("agencies", help="按名称片段查询 tax_base_agency")
    agencies.add_argument("--datasource", help="覆盖连接配置中的 MySQL 数据源")
    agencies.add_argument("--schema", help="覆盖连接配置中的数据库名")
    agencies.add_argument("--name", required=True, type=agency_keyword)
    agencies.add_argument("--limit", type=count_limit, default=100)
    args = parser.parse_args()
    if args.command != "config" and not (args.profile or args.url):
        parser.error("查询须指定 --profile 或 --url")
    if args.command == "logs" and not (args.service or args.label):
        parser.error("日志查询须指定 --service 或 --label")
    if args.command == "logs" and len({key for key, _ in args.label}) != len(args.label):
        parser.error("同一个日志标签只能指定一次")
    try:
        directory = config_directory(args.config_dir)
        if args.command == "config":
            result = manage_config(args, directory)
        else:
            profile = load_profile(directory, args.profile) if args.profile else {"url": args.url}
            if args.command == "agencies":
                result = query_agencies(Grafana(profile["url"], args.user), args, profile)
            else:
                start, end = query_window(args, datetime.now().astimezone())
                result = query_loki(Grafana(profile["url"], args.user), args, profile, start, end)
    except (QueryError, ProfileError, argparse.ArgumentTypeError) as error:
        print(f"查询失败：{error}", file=sys.stderr)
        return 1
    except (KeyError, TypeError, ValueError):
        print("查询失败：响应结构与预期不符", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
