# bsq-grafana

通过 Grafana HTTP API 按微服务查询 Loki 日志，并在已确认的 MySQL 数据源查询单位名称。运行环境为 Python 3.10 或更新版本。

## 安装与配置

在 `bs-grafana-cli` 目录安装。

```bash
pipx install -e .
bsq-grafana config add leqi --url https://med.chinaebill.cn/grafana \
  --service-alias third-rpa=tax-thirdparty-rpa-server \
  --mysql-datasource 乐享云 --mysql-schema lexiangyun
bsq-grafana config list
```

配置默认保存在 `~/.config/bsq-grafana`，可通过 `--config-dir` 或 `BS_GRAFANA_CONFIG_DIR` 指定目录。每个名称对应一份配置，新增保留已有配置。按实例核对服务标签及库映射。已知 Loki 数据源 UID 时，配置里加 `--loki-uid <UID>`，日志查询可直接使用该 UID。

认证使用由私有环境注入的 `GRAFANA_TOKEN`。也可以在终端使用 `--user <账号>` 无回显地输入密码。连接配置只保存实例地址和数据源映射。

## 查询

```bash
bsq-grafana --profile leqi labels --label app --since 30m
bsq-grafana --profile leqi logs --service collect --since 30m --contains '解析失败'
bsq-grafana --profile leqi logs --service third-rpa --contains '<TID>' \
  --start '<带时区的 RFC3339>' --end '<带时区的 RFC3339>'
bsq-grafana --profile leqi agencies --name 旺旺
```

`logs --service` 优先使用配置中的服务别名，否则查询 Loki 标签值。匹配到多个服务时，命令会列出候选，需要用完整名称缩小范围。可用 `--label namespace=<命名空间>` 等标签限定日志。查询时间默认最近 30 分钟，`--since` 可选 `m`、`h`、`d`。

`agencies` 通过 `tax_base_agency.agency_name` 查询字面包含关键词的单位名称。可用 `--datasource`、`--schema` 同时覆盖连接配置。输出为 JSON，`truncated` 表示单位结果超出行数上限。查询失败会返回非零退出码。
