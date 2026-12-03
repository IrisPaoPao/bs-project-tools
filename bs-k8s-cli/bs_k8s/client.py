"""HTTP 认证、私有配置、资源发现及脱敏输出。"""

import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from urllib.parse import quote, urlsplit

import requests


class K8sError(Exception):
    """只包含可安全输出的诊断信息。"""


class ApiError(K8sError):
    def __init__(self, status, method, path, reason=""):
        self.status = status
        super().__init__(f"HTTP {status}: {method} {path.split('?')[0]} {reason}".strip())


def config_path():
    return Path(os.environ.get("BS_K8S_CONFIG", "~/.config/bsq-k8s/config.json")).expanduser()


def private_write(path, content):
    """先写临时文件再替换，确保私有文件权限为 0600。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(content)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def private_json(path, value):
    """先写临时文件再替换，避免配置或会话只写了一半。"""
    private_write(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def read_private(path):
    path = Path(path)
    if not path.is_file():
        raise K8sError(f"找不到配置：{path}；先运行 config add")
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise K8sError(f"私有文件权限过宽，请先 chmod 600 {path}")
    try:
        with path.open(encoding="utf-8") as source:
            return json.load(source)
    except (ValueError, OSError):
        raise K8sError(f"无法读取有效 JSON：{path}") from None


def load_profile(path, name=None):
    cfg = read_private(path)
    name = name or cfg.get("default_profile")
    profile = cfg.get("profiles", {}).get(name)
    if not isinstance(profile, dict):
        raise K8sError("连接别名不存在或未设置默认连接；用 --profile 指定")
    return name, profile


def secret_value(profile, key):
    env_name = profile.get(f"{key}_env")
    if env_name:
        value = os.environ.get(env_name)
        if not value:
            raise K8sError(f"缺少环境变量：{env_name}")
        return value
    value = profile.get(key)
    if not value:
        raise K8sError(f"连接缺少 {key} 或 {key}_env")
    return value


def encode_password(key, password):
    """兼容已核对的 KubeSphere 3.x console /login 协议。"""
    value = base64.b64encode(password.encode("utf-8")).decode()
    if len(value) > len(key):
        key += value[:len(value) - len(key)]
    bits, chars = [], []
    for index, char in enumerate(key):
        num = ord(char) + (ord(value[index]) if index < len(value) else 64)
        bits.append(str(num % 2))
        chars.append(chr(num // 2))
    return base64.b64encode("".join(bits).encode()).decode() + "@" + "".join(chars)


SENSITIVE = re.compile(r"password|passwd|token|secret|credential|authorization|cookie|private.?key|license|client.?key", re.I)


def redact(value, inherited_kind=""):
    """资源输出默认隐藏 Secret、内联环境变量和配置正文，避免意外输出密钥。"""
    if isinstance(value, list):
        return [redact(item, inherited_kind) for item in value]
    if not isinstance(value, dict):
        return value
    obj = {}
    kind = value.get("kind", inherited_kind)
    for key, item in value.items():
        if key in ("managedFields", "last-applied-configuration") or "last-applied-configuration" in key:
            continue
        if key in ("data", "stringData", "binaryData") and kind in ("Secret", "ConfigMap"):
            obj[key] = {name: "<redacted>" for name in item} if isinstance(item, dict) else "<redacted>"
        elif key == "env" and isinstance(item, list):
            obj[key] = [{**redact(env), **({"value": "<redacted>"} if "value" in env else {})} for env in item]
        elif key in ("command", "args"):
            obj[key] = "<redacted>"
        elif SENSITIVE.search(key):
            obj[key] = "<redacted>"
        elif key == "annotations" and isinstance(item, dict):
            obj[key] = {name: "<redacted>" for name in item}
        elif key == "items" and kind.endswith("List"):
            obj[key] = redact(item, kind[:-4])
        else:
            obj[key] = redact(item)
    return obj


def segment(value):
    if not value or value in (".", "..") or any(c in value for c in "/?#%\\"):
        raise K8sError("资源名称、命名空间或 API 路径段无效")
    return quote(value, safe="")


def _builtin_group(api_version, specs):
    base = "/api/v1" if api_version == "v1" else f"/apis/{api_version}"
    return [
        {
            "name": name,
            "singularName": singular,
            "kind": kind,
            "namespaced": namespaced,
            "shortNames": list(shorts),
            "apiVersion": api_version,
            "base": base,
        }
        for name, singular, kind, namespaced, shorts in specs
    ]


# 低权限账号可能缺少集群级 discovery 权限但有命名空间资源权限；仅在 discovery 接口返回 403 时回退。
_BUILTIN_STANDARD_GROUPS = {
    "v1": _builtin_group("v1", [
        ("pods", "pod", "Pod", True, ("po",)),
        ("services", "service", "Service", True, ("svc",)),
        ("configmaps", "configmap", "ConfigMap", True, ("cm",)),
        ("secrets", "secret", "Secret", True, ()),
        ("events", "event", "Event", True, ("ev",)),
        ("endpoints", "endpoints", "Endpoints", True, ("ep",)),
        ("serviceaccounts", "serviceaccount", "ServiceAccount", True, ("sa",)),
        ("persistentvolumeclaims", "persistentvolumeclaim", "PersistentVolumeClaim", True, ("pvc",)),
        ("replicationcontrollers", "replicationcontroller", "ReplicationController", True, ("rc",)),
        ("namespaces", "namespace", "Namespace", False, ("ns",)),
        ("nodes", "node", "Node", False, ("no",)),
        ("persistentvolumes", "persistentvolume", "PersistentVolume", False, ("pv",)),
    ]),
    "apps/v1": _builtin_group("apps/v1", [
        ("deployments", "deployment", "Deployment", True, ("deploy",)),
        ("statefulsets", "statefulset", "StatefulSet", True, ("sts",)),
        ("daemonsets", "daemonset", "DaemonSet", True, ("ds",)),
        ("replicasets", "replicaset", "ReplicaSet", True, ("rs",)),
    ]),
    "batch/v1": _builtin_group("batch/v1", [
        ("jobs", "job", "Job", True, ()),
        ("cronjobs", "cronjob", "CronJob", True, ("cj",)),
    ]),
    "networking.k8s.io/v1": _builtin_group("networking.k8s.io/v1", [
        ("ingresses", "ingress", "Ingress", True, ("ing",)),
        ("networkpolicies", "networkpolicy", "NetworkPolicy", True, ("netpol",)),
    ]),
    "rbac.authorization.k8s.io/v1": _builtin_group("rbac.authorization.k8s.io/v1", [
        ("roles", "role", "Role", True, ()),
        ("rolebindings", "rolebinding", "RoleBinding", True, ()),
        ("clusterroles", "clusterrole", "ClusterRole", False, ()),
        ("clusterrolebindings", "clusterrolebinding", "ClusterRoleBinding", False, ()),
    ]),
    "storage.k8s.io/v1": _builtin_group("storage.k8s.io/v1", [
        ("storageclasses", "storageclass", "StorageClass", False, ("sc",)),
    ]),
}

BUILTIN_STANDARD_RESOURCES = [item for group in _BUILTIN_STANDARD_GROUPS.values() for item in group]

BUILTIN_VERSIONED_RESOURCES = {
    **_BUILTIN_STANDARD_GROUPS,
    "metrics.k8s.io/v1beta1": _builtin_group("metrics.k8s.io/v1beta1", [
        ("pods", "pod", "PodMetrics", True, ()),
        ("nodes", "node", "NodeMetrics", False, ()),
    ]),
    "autoscaling/v1": _builtin_group("autoscaling/v1", [
        ("horizontalpodautoscalers", "horizontalpodautoscaler", "HorizontalPodAutoscaler", True, ("hpa",)),
    ]),
    "autoscaling/v2": _builtin_group("autoscaling/v2", [
        ("horizontalpodautoscalers", "horizontalpodautoscaler", "HorizontalPodAutoscaler", True, ("hpa",)),
    ]),
}


class Client:
    def __init__(self, profile, *, name="default", config=None, timeout=20, session=None):
        self.profile = profile
        self.name = name
        self.config = Path(config) if config else config_path()
        self.timeout = timeout
        self.session = session or requests.Session()
        self.base = profile.get("url", "").rstrip("/")
        url = urlsplit(self.base)
        if url.scheme not in ("http", "https") or not url.netloc or url.username or url.password or url.query or url.fragment:
            raise K8sError("url 必须为无账号、查询参数和片段的 HTTP(S) 地址")
        if profile.get("verify_tls", True) is not True:
            raise K8sError("不支持关闭 TLS 校验；自签证书请配置 ca_file")
        self.verify = profile.get("ca_file") or True
        self.mode = profile.get("mode", "kubesphere")
        if self.mode not in ("kubesphere", "kubernetes"):
            raise K8sError("mode 必须是 kubesphere 或 kubernetes")
        prefix = profile.get("api_prefix", "")
        if prefix and (not prefix.startswith("/") or ".." in prefix or any(x in prefix for x in "?#%\\")):
            raise K8sError("api_prefix 必须是安全的绝对路径")
        self.prefix = prefix.rstrip("/")
        self.client_cert, self.client_key = self._validate_client_cert(profile)
        self.resources = None
        self.logged_in = False
        self.auth_username = None

    def _validate_client_cert(self, profile):
        cert = profile.get("client_cert")
        key = profile.get("client_key")
        if not cert and not key:
            return None, None
        if self.mode != "kubernetes":
            raise K8sError("客户端证书认证仅支持 kubernetes 模式")
        if not cert or not key:
            raise K8sError("client_cert 与 client_key 必须成对配置")
        cert_path = Path(cert).expanduser()
        key_path = Path(key).expanduser()
        if not cert_path.is_file():
            raise K8sError(f"找不到客户端证书：{cert_path}")
        if not key_path.is_file():
            raise K8sError(f"找不到客户端私钥：{key_path}")
        if stat.S_IMODE(key_path.stat().st_mode) & 0o077:
            raise K8sError(f"客户端私钥权限过宽，请先 chmod 600 {key_path}")
        return str(cert_path), str(key_path)

    def _request(self, method, path, **kwargs):
        if not path.startswith("/") or path.startswith("//") or ".." in path or "\\" in path:
            raise K8sError("只允许当前连接下的绝对 API 路径")
        try:
            response = self.session.request(method, self.base + path, timeout=self.timeout,
                                            verify=self.verify, allow_redirects=False, **kwargs)
        except requests.RequestException as exc:
            # 不输出 requests 异常正文，URL、代理或响应中可能包含认证材料。
            raise K8sError(f"请求失败（{type(exc).__name__}）；写请求不自动重试，请先查询实际状态") from None
        return response

    def _cache_path(self, password):
        identity = json.dumps([self.base, self.profile.get("username"), password,
                               self.profile.get("encrypt_key", "kubesphere")])
        digest = hashlib.sha256(identity.encode()).hexdigest()
        return self.config.parent / "sessions" / f"{digest}.json"

    @staticmethod
    def _jwt_claims(token):
        try:
            body = token.split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
            return claims if isinstance(claims, dict) else {}
        except (IndexError, KeyError, ValueError, TypeError):
            return {}

    def resolved_username(self):
        return self.auth_username or self.profile.get("username")

    def login(self, force=False):
        if self.logged_in and not force:
            return
        if self.mode == "kubernetes":
            if self.client_cert and self.client_key:
                self.session.cert = (self.client_cert, self.client_key)
                self.logged_in = True
                return
            self.session.headers["Authorization"] = "Bearer " + secret_value(self.profile, "token")
            self.logged_in = True
            return
        password = secret_value(self.profile, "password")
        path = self._cache_path(password)
        if path.exists() and not force:
            cached = read_private(path)
            if cached.get("expires_at", 0) > time.time() + 30 and cached.get("token"):
                self.session.cookies.set("token", cached["token"])
                claims = self._jwt_claims(cached["token"])
                self.auth_username = claims.get("username") or claims.get("sub")
                self.logged_in = True
                return
        if not self.profile.get("username"):
            raise K8sError("连接缺少 username")
        self.session.cookies.clear()
        response = self._request("POST", "/login", json={
            "username": self.profile["username"],
            "encrypt": encode_password(self.profile.get("encrypt_key", "kubesphere"), password),
        })
        tokens = [cookie.value for cookie in self.session.cookies if cookie.name == "token"]
        if response.status_code not in (200, 302) or not tokens:
            raise K8sError(f"KubeSphere 登录失败（HTTP {response.status_code}）；未输出响应正文")
        token = tokens[-1]
        # JWT 仅解码有效期与用户标识，认证有效性始终由服务端判断。
        claims = self._jwt_claims(token)
        self.auth_username = claims.get("username") or claims.get("sub")
        expiry = time.time() + 300
        try:
            expiry = min(float(claims["exp"]), time.time() + 86400)
        except (KeyError, ValueError, TypeError):
            pass
        private_json(path, {"token": token, "expires_at": expiry})
        self.logged_in = True

    def request(self, method, path, *, body=None, params=None, content_type=None, text=False, stream=False):
        self.login()
        kwargs = {"params": params or {}, "stream": stream}
        if body is not None:
            kwargs["data"] = json.dumps(body, ensure_ascii=False).encode("utf-8")
            kwargs["headers"] = {"Content-Type": content_type or "application/json"}
        response = self._request(method, self.prefix + path, **kwargs)
        if not response.ok:
            status = response.status_code
            response.close()
            reason = "会话无效，请运行 login --refresh 后查询实际状态" if status == 401 else ""
            raise ApiError(status, method, path, reason)
        if 300 <= response.status_code < 400 or "text/html" in response.headers.get("Content-Type", ""):
            response.close()
            raise K8sError("接口返回重定向或 HTML，可能会话失效或 API 路径不受支持；请核对连接")
        if stream:
            return response
        if text:
            return response.text
        if response.status_code == 204 or not response.content:
            return {}
        try:
            return response.json()
        except ValueError:
            raise K8sError("接口未返回有效 JSON；未输出响应正文") from None

    def list(self, path, params=None):
        """遵循 continue 分页，不能将首批数据当成全部资源。"""
        params = dict(params or {})
        params.setdefault("limit", 500)
        items, seen = [], set()
        while True:
            result = self.request("GET", path, params=params)
            items.extend(result.get("items", []))
            token = result.get("metadata", {}).get("continue")
            if not token:
                return {**result, "items": items}
            if token in seen:
                raise K8sError("服务端返回重复分页游标，停止读取")
            seen.add(token)
            params["continue"] = token

    def discover(self):
        if self.resources is not None:
            return self.resources
        versions = ["v1"]
        apis_forbidden = False
        # KubeSphere console 的代理路由要求尾部斜线；/apis 会落到前端 HTML。
        try:
            groups = self.request("GET", "/apis/").get("groups", [])
        except ApiError as exc:
            if exc.status != 403:
                raise
            apis_forbidden = True
            groups = []
        for group in groups:
            preferred = group.get("preferredVersion", {}).get("groupVersion")
            if preferred:
                versions.append(preferred)
        resources = []
        forbidden_versions = set()
        for version in versions:
            path = "/api/v1" if version == "v1" else "/apis/" + version
            try:
                listing = self.request("GET", path)
            except ApiError as exc:
                if exc.status == 403:
                    forbidden_versions.add(version)
                    continue
                if exc.status in (404, 503):
                    continue
                raise
            for item in listing.get("resources", []):
                if "/" not in item["name"]:
                    resources.append({**item, "apiVersion": version, "base": path})
        # 低权限账号无集群级 discovery 权限时，保留已成功获取的资源，仅用内置标准表补齐被 403 拒绝的部分。
        seen = {(item["apiVersion"], item["name"]) for item in resources}
        if apis_forbidden:
            for item in BUILTIN_STANDARD_RESOURCES:
                if (item["apiVersion"], item["name"]) not in seen:
                    resources.append(dict(item))
                    seen.add((item["apiVersion"], item["name"]))
        elif forbidden_versions:
            for version in forbidden_versions:
                for item in BUILTIN_VERSIONED_RESOURCES.get(version, ()):
                    if (item["apiVersion"], item["name"]) not in seen:
                        resources.append(dict(item))
                        seen.add((item["apiVersion"], item["name"]))
        self.resources = resources
        return resources

    def resolve(self, resource, api_version=None):
        aliases = {"deploy": "deployments", "sts": "statefulsets", "ds": "daemonsets",
                   "po": "pods", "svc": "services", "ns": "namespaces", "cm": "configmaps",
                   "rs": "replicasets", "no": "nodes", "cj": "cronjobs", "sa": "serviceaccounts"}
        resource = aliases.get(resource.lower(), resource)
        # 指定版本时直接发现该版本，支持旧版与非首选 CRD 版本。
        if api_version:
            if not re.fullmatch(r"[a-zA-Z0-9.-]+(?:/[a-zA-Z0-9]+)?", api_version):
                raise K8sError("apiVersion 格式无效")
            base = "/api/v1" if api_version == "v1" else "/apis/" + api_version
            try:
                choices = [{**x, "apiVersion": api_version, "base": base}
                           for x in self.request("GET", base).get("resources", []) if "/" not in x["name"]]
            except ApiError as exc:
                if exc.status == 403 and api_version in BUILTIN_VERSIONED_RESOURCES:
                    choices = [dict(x) for x in BUILTIN_VERSIONED_RESOURCES[api_version]]
                else:
                    raise
        else:
            choices = self.discover()
        found = [x for x in choices if resource.lower() in
                 [x["name"].lower(), x.get("singularName", "").lower(), x["kind"].lower(),
                  *(s.lower() for s in x.get("shortNames", [])),
                  (x["name"] + "." + x["apiVersion"].split("/")[0]).lower()]]
        if len(found) > 1:
            # 同名资源优先标准稳定组，否则要求明确 API 版本。
            standard = [x for x in found if x["apiVersion"] in ("v1", "apps/v1", "batch/v1", "networking.k8s.io/v1")]
            found = standard if len(standard) == 1 else found
        if len(found) != 1:
            raise K8sError(f"资源 {resource} 未找到或存在歧义；用 api-resources 查询并指定 --api-version")
        return found[0]

    def resource_path(self, resource, namespace=None, name=None, all_namespaces=False):
        base = resource["base"]
        if resource["namespaced"]:
            if namespace:
                base += "/namespaces/" + segment(namespace)
            elif not all_namespaces:
                raise K8sError("必须显式指定 --namespace（或连接中配置 namespace）；跨空间查询用 -A")
            if name and not namespace:
                raise K8sError("按名称操作必须指定命名空间")
        base += "/" + segment(resource["name"])
        return base + ("/" + segment(name) if name else "")


def clone(value):
    return copy.deepcopy(value)
