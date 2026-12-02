# cf-isp-dns

在 Linux VPS 上，把一份公共 Cloudflare 优选 IPv4 列表同步到华为云公网 DNS 的一个主机名。支持电信、联通、移动、全网默认。多个业务子域名可以通过 CNAME 复用这个入口。业务域名在 Cloudflare 的 HTTPS 证书与回源由站点自行配置。

程序从 [enhanced-FaaS-in-China 的 Cf.json](https://github.com/xingpingcn/enhanced-FaaS-in-China/blob/main/Cf.json) 读取分组，用 [Cloudflare 公布的 IPv4 网段](https://www.cloudflare.com/ips/) 校验，再调用华为云官方 Python SDK。列表反映上游选址，具体业务域名的三网速度需用实际访问测量。

## 安装与配置

使用 Linux、systemd 和 Python 3.11。以下命令以 root 身份运行。将源码解包或克隆到 `/opt/cf-isp-dns`，由 root 管理源码和虚拟环境，并确保服务用户可以读取源码、执行 Python。实际配置存放在此目录的 `.env`；程序从环境变量读取配置，不会自动加载 `.env`。

```sh
cd /opt/cf-isp-dns
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements.txt
if [ ! -e .env ] && [ ! -L .env ]; then
    (umask 077; set -C; cat .env.example > .env)  # 排他创建，保留已有配置
fi
test ! -L .env && chown root:root .env && chmod 600 .env
```

编辑 `/opt/cf-isp-dns/.env`。`DNS_HOST` 填需要维护的完整主机名，`DNS_ZONE_ID` 填其华为云公网区域 ID，`DNS_TTL` 默认 300 秒。填写 IAM 用户的 `HUAWEICLOUD_ACCESS_KEY`、`HUAWEICLOUD_SECRET_KEY`、对应的 `HUAWEICLOUD_REGION` 与 `HUAWEICLOUD_PROJECT_ID`。使用字面量 `KEY=value`，不要依赖 shell 变量替换。`.env` 保持 root:root、权限 600；systemd 管理器读取它并向服务传递环境变量，服务仍以 DynamicUser 运行。

如果从旧版升级，先停用旧定时器并确认服务已经结束，再把原 `/etc/cf-isp-dns.env` 通过安全方式迁入项目的 `.env`，核对目标 zone 和主机名。保留已有配置，勿用空白模板覆盖。重新安装下文的服务单元并执行 `daemon-reload` 后，新的服务才会使用项目内配置；确认运行正常后再处理旧配置副本。

日常运行需要查询区域记录集列表和更新记录集的权限 `dns:recordset:list`、`dns:recordset:update`，首次自动建记录还需要 `dns:recordset:create` 及华为云 IAM 要求的依赖权限。按目标 zone、记录名称和 A 类型收窄写权限。也可以在控制台先建好四组记录，随后直接使用 `apply`。[IAM 授权项](https://support.huaweicloud.com/api-dns/Permission.html) · [批量更新 API](https://support.huaweicloud.com/api-dns/BatchUpdateRecordSetWithLine.html)

## 首次运行

```sh
cd /opt/cf-isp-dns
set -a
. ./.env
set +a
export DNS_STATE_DIR=/var/lib/cf-isp-dns
.venv/bin/python cf_isp_dns.py feed       # 只读公开数据，无需凭证
.venv/bin/python cf_isp_dns.py plan       # 查云端并显示预计改动
.venv/bin/python cf_isp_dns.py bootstrap  # 创建缺失线路，同步现有线路
.venv/bin/python cf_isp_dns.py plan       # 对同一批数据应返回 changes: []
```

`bootstrap` 先批量更新需要变更的已有记录，再逐条创建缺失的记录集；每次创建前重新读取云端，发现目标线路已存在、CNAME 或特殊记录时中止。上一条操作仍处于非 ACTIVE 状态时也会中止，待云端就绪后再核对、重试。后续创建失败时，前面的更新或创建可能已经成功。遇到中断先运行 `plan` 核对，再在记录就绪后重跑。日常 `apply` 仅更新已有的四组，某组缺失时退出并记录错误。重复、禁用、别名、健康检查或备用 A 记录需要人工处理。批量更新前会再次检查记录的约束和原值。

手动运行和 systemd 默认都使用 `/var/lib/cf-isp-dns` 的同一把锁，不再随工作目录创建 `.state`。测试或独立部署可设置 `DNS_STATE_DIR`，但必须是非空绝对路径；同一主机名的所有写入者必须使用同一个状态目录。锁不能协调另一台服务器或云控制台；创建前检查也不能消除最后一次读取与提交之间的竞态，因此迁移时仍须先停旧机再启新机。

每次准备写入前，程序先把云端旧记录持久化到状态目录的 `before-<时间>-<随机值>.json`。已有记录用同一批请求修改，再回读检查状态、TTL 和地址；只有回读确认成功后，才原子更新 `last-before.json`，使其表示最近一次已确认成功操作之前的状态，并把本次历史改名为 `confirmed-before-*.json`。自动保留最近 100 份已确认历史及 `last-before.json`；失败、部分创建、结果不确定以及旧版遗留的 `before-*.json` 永不自动删除。没有差异时不创建快照。

快照总数上限为 1024、总容量上限为 16 MiB，写入前预留本次快照及确认文件的空间；超过上限会在云端修改前退出并提示归档，避免无限占用磁盘。需要归档时先停定时器并等待所有同步进程结束，把较旧历史安全移到状态目录之外，再恢复定时器。保留最近恢复点，对未确认快照先核对云端结果，不能仅按时间直接删除。

数据源抓取失败、缺少运营商分组、任一分组为空或超过 50 个地址、上游发布超过 3 小时、出现非 Cloudflare IPv4 时，程序以错误状态退出并保留云端旧值。任一分组为空时保留整批是本项目的策略。同步按 IP 集合判断变化，单纯调换顺序不会写入。

## 定时运行

```sh
cd /opt/cf-isp-dns
install -m 644 deploy/cf-isp-dns.service deploy/cf-isp-dns.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now cf-isp-dns.timer
systemctl list-timers cf-isp-dns.timer
journalctl -u cf-isp-dns.service -n 30 --no-pager
```

定时器约每 10 分钟运行，附带 0–30 秒的随机延迟，`AccuracySec=1s`；系统负载和关机期间仍可能延后，并非严格的执行时间保证。程序单次运行总时限为 150 秒，systemd 另设 180 秒的启动时限，避免任务一直占住后续调度。超时若发生在提交之后，云端结果可能尚未确认；先查看日志、快照并运行 `plan`，不要假定没有写入。

## 迁移与恢复

1. 使用与已部署版本一致的版本化迁移包，先用随包的 `cf-isp-dns-v<版本>.SHA256SUMS` 校验，再解包到新服务器的 `/opt/cf-isp-dns`。包内 `VERSION` 和 `RELEASE.json` 记录版本、Git 提交及源码哈希；不要使用已弃用的 `v0.1` 包。重新创建 Python 3.11 虚拟环境并按锁文件安装依赖。不要复制旧 `.venv`，它可能包含旧机器的绝对路径和平台相关文件。此时不要启动新机定时器，也不要运行 `apply/bootstrap`。
2. 通过 SSH/SCP 等安全通道传输 `.env`，或为新机签发独立凭证。确认它是普通文件，恢复 root:root、600 权限。按“首次运行”的方式加载环境，仅执行 `feed` 和 `plan`，核对 zone、主机名及预计变更；已有记录可以直接复用。
3. 在旧机停用定时器，然后确认服务进程已经结束。停止 timer 不会停止已经运行的 service；若 `ActiveState` 仍为 `activating/active/deactivating`，等待其结束并再次检查。

   ```sh
   systemctl disable --now cf-isp-dns.timer
   systemctl show cf-isp-dns.service -p ActiveState -p SubState -p MainPID
   ```

   只有服务为 `inactive` 或 `failed` 且 `MainPID=0`，并确认没有手动运行的同步进程时，才切换写入者。如果旧机任务超时或失败，先检查日志和云端 `plan`，确认是否有部分或结果不确定的写入。
4. 旧机停止写入后，安全备份或转移其恢复快照。systemd 可能把 `/var/lib/cf-isp-dns` 映射到 `/var/lib/private/cf-isp-dns`；保留快照 JSON 即可，不复制 `sync.lock`、旧动态 UID 权属或整个状态目录符号链接。快照不是新机继续同步的必需条件，但应保留以备恢复。
5. 在新机安装服务单元、执行 `daemon-reload`，再启用定时器并检查首次运行日志。不要同时保留两台服务器作为写入者。若更换安装目录，应同时修改单元中的 `WorkingDirectory`、`EnvironmentFile` 和 `ExecStart` 路径。

需要恢复地址时，先停用定时器并确认所有写入进程已结束。最近一次成功操作可参考 `last-before.json`；更早的已确认操作可参考 `confirmed-before-*.json`；失败、部分创建或结果不确定的尝试，应选择对应的 `before-*.json` 并与当前云端记录比较。按 zone、主机名和记录 ID 人工恢复所需地址、TTL 等字段；bootstrap 新建记录未存在于旧快照中，需要另外核对。程序不会在结果不确定时自动回滚。恢复后运行 `plan` 了解下一次同步会做什么，确认后再恢复定时运行。

## 源码归档

`.env`、其备份及本地状态不应放入 Git 或公开源码包。`.gitignore` 防止通常的误提交，`.gitattributes` 让归档排除这些路径；空白 `.env.example` 会保留。发布前更新 `VERSION`、运行测试并提交全部源码修改，然后给该提交添加对应版本标签。发布工具拒绝未提交修改、缺失或不匹配的标签，避免迁移包再次落后于工作区：

```sh
.venv/bin/python -m unittest -v
# 提交已审查的源码后：
git tag -a "v$(cat VERSION)" -m "Release $(cat VERSION)"
python3 tools/build_release.py --output-dir /root/projects/exports
cd /root/projects/exports
sha256sum -c cf-isp-dns-v0.2.0.SHA256SUMS
```

产物为 `cf-isp-dns-v<版本>.zip`、同名 `.tar.gz` 和 `.SHA256SUMS`；两个源码包均含 `RELEASE.json`，不含 `.env`、虚拟环境或运行快照。部署必须使用这一份已校验归档，并核对部署文件与清单哈希。旧包移动到明确标记的 `obsolete/` 目录，不能作为新迁移来源。源码提交和版本标签仅在本地保存时，还应把迁移包备份到服务器之外。

不要把包含真实 `.env` 的整个部署目录直接作为普通源码备份或公开发布包。迁移时单独通过安全通道传输凭证；如果凭证已经进入 Git 历史，忽略规则不能移除它，应撤销并更换凭证。

## 开发

```sh
.venv/bin/python -m unittest -v
```

测试覆盖输入校验、特殊记录及并发变更、预览、首次创建、重复同步、查询约束、快照恢复和运行时限。GitHub Actions 配置为 push 和 pull request 运行离线测试；它们不能替代真实 IAM 权限、云端回读和服务器迁移验证。

SDK 暂固定为官方 3.1.189，并配合已修复 CVE-2026-106435 的 PyMongo 4.18.3。较新的 SDK 3.1.224 精确依赖受影响的 PyMongo 4.18.2，因此本项目选用允许安全依赖组合的版本；后续升级需同时核对 SDK 约束、DNS 请求/响应字段和哈希锁文件。
