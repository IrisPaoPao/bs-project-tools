# bs-api-cli

通过 HTTP 调用博思开放平台 / 行业应用 V2.0 加密接口的跨平台 CLI（命令为 `bsq-api`），用于替代 Windows GUI 工具 `Api-Tool-Plus.exe`。

Python 3.10+；依赖 `requests`、`pycryptodome`。仅通过标准 HTTP + V2.0（AES-128-ECB + PKCS7 + SHA-512）协议通信，不依赖 PyQt6 或浏览器。

## 安装

```bash
cd /path/to/bs-project-tools/bs-api-cli
pipx install -e . --force
bsq-api --help
```

## 连接配置

默认配置文件为 `~/.config/bsq-api/config.json`（权限要求 `0600`），可通过环境变量 `BS_API_CONFIG` 或 `--config` 切换。真实地址与密钥仅保存在私有配置文件中，不写入代码仓库。

```bash
# 1. 推荐：引用环境变量中的 app_key
bsq-api config add demo \
  --url http://api.example.internal/industry-demo \
  --app-id DEMO_APP_001 \
  --app-key-env BS_API_DEMO_KEY \
  --branch VOUCHER \
  --default

# 2. 也可从 Api-Tool-Plus 的 api_config.json 或工程 ZIP 导入（自动过滤无效调试项）
bsq-api config import-tool /path/to/api_config.json --default-first

# 3. 查看脱敏后的连接清单与切换默认连接
bsq-api config list -o table
bsq-api config use demo
```

## 接口发现与通用调用

全局参数（`-p/--profile`、`--config`、`--url`、`--app-id`、`--app-key-env`、`--timeout`、`--no-verify-tls`、`-o`）可写在子命令前或后。

```bash
# 拉取分支/类型与加密版本列表
bsq-api -p demo types -o table
bsq-api -p demo versions

# 查询指定分支下的接口清单，并提取标准入参模板
bsq-api -p demo apis -b VOUCHER --search Voucher -o table
bsq-api -p demo template invoiceBusVoucher -b VOUCHER --save-to /tmp/issue.json

# 预演构造加密信封（不发请求），确认无误后再实际调用
bsq-api -p demo call invoiceBusVoucher -b VOUCHER -f /tmp/issue.json --dry-run
bsq-api -p demo call invoiceBusVoucher -b VOUCHER -f /tmp/issue.json
```

默认会对业务响应中的 `message` 自动做嵌套 JSON / Base64 解码；如需保留原始返回，追加 `--raw-message`。加 `--show-envelope` 可查看外层加解密信封。

## 电子凭证快捷命令（V1.0.5）

`voucher` 子命令默认优先使用连接配置中的 `default_branch`，未配置时回退为 `VOUCHER`：

```bash
# 凭证开具（--file-pdf / --attach-zip 自动转 Base64）
bsq-api -p demo voucher issue -f /tmp/issue.json --dry-run
bsq-api -p demo voucher issue -f /tmp/issue.json

# 按流水号或凭证编号查询
bsq-api -p demo voucher query --bus-no 202611270001
bsq-api -p demo voucher query --voucher-code VCH0001

# 凭证作废
bsq-api -p demo voucher writeoff --voucher-code VCH0001 --operator 张三 --reason 开具信息有误

# 凭证下载（自动解码并保存 PDF/XML 到指定目录）
bsq-api -p demo voucher download --voucher-code VCH0001 --save-dir ./downloads
```

## 离线报文加解密

```bash
bsq-api -p demo crypto encrypt -d '{"busNo":"123"}'
bsq-api -p demo crypto decrypt -f /tmp/response_envelope.json
```

## 退出码说明

- `0`：调用成功（`dry-run` 或服务端 `result == "S0000"`）
- `2`：HTTP 通信及验签解密成功，但业务 `result != "S0000"`（标准输出仍返回完整解包 JSON）
- `1`：参数、配置、网络或签名/解密异常（错误 JSON 输出到 stderr）

## 测试

```bash
python3 -m unittest discover -s tests -v
```
