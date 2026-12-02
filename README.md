# cf-isp-dns

在 Linux VPS 上，把一份公共 Cloudflare 优选 IPv4 列表同步到华为云公网 DNS 的一个主机名。支持电信、联通、移动、全网默认。多个业务子域名可以通过 CNAME 复用这个入口。业务域名在 Cloudflare 的 HTTPS 证书与回源由站点自行配置。

程序从 [enhanced-FaaS-in-China 的 Cf.json](https://github.com/xingpingcn/enhanced-FaaS-in-China/blob/main/Cf.json) 读取分组，用 [Cloudflare 公布的 IPv4 网段](https://www.cloudflare.com/ips/) 校验，再调用华为云官方 Python SDK。列表反映上游选址，具体业务域名的三网速度需用实际访问测量。

## 安装与配置

使用 Linux 和 Python 3.11。以下命令以管理员身份运行。将源码解包或克隆到 `/opt/cf-isp-dns`，确保服务用户可以读取该目录。

```sh
cd /opt/cf-isp-dns
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements.txt
install -m 600 .env.example /etc/cf-isp-dns.env  # 仅首次创建
```

编辑 `/etc/cf-isp-dns.env`。`DNS_HOST` 填需要维护的完整主机名，`DNS_ZONE_ID` 填其华为云公网区域 ID，`DNS_TTL` 默认 300 秒。填写 IAM 用户的 `HUAWEICLOUD_ACCESS_KEY`、`HUAWEICLOUD_SECRET_KEY`、对应的 `HUAWEICLOUD_REGION` 与 `HUAWEICLOUD_PROJECT_ID`。配置文件由 systemd 读取，源码归档仅包含空白凭证模板。

日常运行需要查询区域记录集列表和更新记录集的权限 `dns:recordset:list`、`dns:recordset:update`，首次自动建记录还需要 `dns:recordset:create` 及华为云 IAM 要求的依赖权限。按目标 zone、记录名称和 A 类型收窄写权限。也可以在控制台先建好四组记录，随后直接使用 `apply`。[IAM 授权项](https://support.huaweicloud.com/api-dns/Permission.html) · [批量更新 API](https://support.huaweicloud.com/api-dns/BatchUpdateRecordSetWithLine.html)

## 首次运行

```sh
cd /opt/cf-isp-dns
set -a
. /etc/cf-isp-dns.env
set +a
export DNS_STATE_DIR=/var/lib/cf-isp-dns
.venv/bin/python cf_isp_dns.py feed       # 只读公开数据，无需凭证
.venv/bin/python cf_isp_dns.py plan       # 查云端并显示预计改动
.venv/bin/python cf_isp_dns.py bootstrap  # 创建缺失线路，同步现有线路
.venv/bin/python cf_isp_dns.py plan       # 对同一批数据应返回 changes: []
```

`bootstrap` 逐条创建缺失的记录集，遇到中断可在记录就绪后重跑。日常 `apply` 仅更新已有的四组，某组缺失时退出并记录错误。单次变更会先保存上次云端记录至 `$DNS_STATE_DIR/last-before.json`，用同一批请求修改已有记录，再回读检查状态、TTL 和地址。只有实际改动才生成新快照。重复、禁用、别名、健康检查或备用 A 记录需要人工处理。

数据源抓取失败、缺少运营商分组、任一分组为空或超过 50 个地址、上游发布超过 3 小时、出现非 Cloudflare IPv4 时，程序以错误状态退出并保留云端旧值。任一分组为空时保留整批是本项目的策略。同步按 IP 集合判断变化，单纯调换顺序不会写入。

## 定时运行与迁移

```sh
cd /opt/cf-isp-dns
install -m 644 deploy/cf-isp-dns.service deploy/cf-isp-dns.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now cf-isp-dns.timer
systemctl list-timers cf-isp-dns.timer
journalctl -u cf-isp-dns.service -n 30 --no-pager
```

定时器每 10 分钟运行，附带最多 30 秒的随机延迟。迁移时，先在新机重新安装依赖，通过 SSH 等安全通道单独传输配置，运行 `plan` 验证读权限。再在旧机执行 `systemctl disable --now cf-isp-dns.timer` 并确认 `cf-isp-dns.service` 已结束，然后在新机启动定时器。已有云端记录可直接复用。需要恢复地址时，先停用定时器，查看迁移前保存的 `last-before.json`，按记录 ID 恢复原值，再运行 `plan` 核对。

## 开发

```sh
.venv/bin/python -m unittest -v
```

测试覆盖分组校验、特殊记录、预览、首次创建和重复同步。GitHub Actions 配置为 push 和 pull request 运行这些离线测试。
