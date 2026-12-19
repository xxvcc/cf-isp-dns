# cf-isp-dns

将公共 Cloudflare 优选 IPv4 列表同步到华为云 DNS，为一个主机名维护默认、电信、联通、移动四组 A 记录，也可以额外同步一个精确 CNAME 目标。适合在 Linux 服务器上通过 systemd 定时运行。

程序使用华为云官方 Python SDK，只在地址或 TTL 有变化时提交更新；写入前保存恢复快照，写入后回读确认。支持可选的 Telegram 重要故障与恢复通知。`DNS_HOST` 可以是普通主机名，也可以是最左侧单层泛解析主机名，例如 `*.cf.ff.cd`。`DNS_ALIAS_HOST` 可以额外维护一个精确主机名，泛解析模式下必须填写 `DNS_HOST` 去掉 `*.` 后的 apex，例如 `cf.ff.cd`，供 CNAME 指向。推荐将项目与运行程序统一放在 `/opt/cf-isp-dns`，只维护这里的一份 `.env`；迁移服务器时单独安全传输配置。

- 数据源：[cfhub 优选 IP](https://cfhub.1molchuan.top/) / [公开 JSON API](https://cfhub.1molchuan.top/api/v1/pools)
- 地址校验：[Cloudflare 官方 IPv4 网段](https://www.cloudflare.com/ips/)
- 运行环境：Linux、systemd、Python 3.11
- 版本记录：[CHANGELOG.md](CHANGELOG.md)

## 目录

- [工作方式与适用范围](#工作方式与适用范围)
- [关于其他优选列表](#关于其他优选列表)
- [准备域名与华为云配置](#准备域名与华为云配置)
- [安装程序](#安装程序)
- [填写配置文件](#填写配置文件)
- [首次验证与创建记录](#首次验证与创建记录)
- [启用定时运行](#启用定时运行)
- [Telegram 故障通知](#telegram-故障通知)
- [应用日志](#应用日志)
- [日常维护与故障排查](#日常维护与故障排查)
- [快照与恢复](#快照与恢复)
- [升级与迁移服务器](#升级与迁移服务器)
- [开发与发布](#开发与发布)

## 工作方式与适用范围

```mermaid
flowchart LR
    A["cfhub 投票与 ECH 实测池"] --> C["校验发布时间、分组和 IPv4"]
    B["Cloudflare 官方网段"] --> C
    C --> D["比较华为云现有记录"]
    D --> E["有差异：保存快照、同步、回读"]
```

以 `cfip.example.com` 为例，程序管理以下四组记录：

| 上游分组 | 华为云线路标识 | DNS 类型 |
| --- | --- | --- |
| `default` | `default_view`（全网默认） | A |
| `dianxin` | `Dianxin`（电信） | A |
| `liantong` | `Liantong`（联通） | A |
| `yidong` | `Yidong`（移动） | A |

每条线路可包含多个 IPv4 地址。程序只读取 cfhub 已发布的全国、电信、联通、移动 IPv4 池，忽略 IPv6、教育网、国内云厂商和其他线路。任一必需线路暂未发布、过期或校验失败时，`feed`、`plan` 和写入模式都会拒绝本轮数据并保持现有 DNS，不会用不完整池继续更新。程序不做本机测速，不管理 IPv6、域名注册、HTTPS 证书或 Cloudflare 回源配置；“优选”结果来自 cfhub 的志愿者 ECH 实测与投票，实际业务效果需要自行测量。

其他业务主机名可以通过 CNAME 指向该入口，例如 `www.example.net → cfip.example.com`，但业务域名仍需正确配置 Cloudflare 接入、证书和回源。泛解析只匹配下一层主机名，例如 `a.cf.ff.cd`；它不匹配 `cf.ff.cd` 本身。需要将 CNAME 指向 `cf.ff.cd` 时，可同时设置 `DNS_HOST=*.cf.ff.cd` 和 `DNS_ALIAS_HOST=cf.ff.cd`，程序会为两个主机名维护相同的四条线路 A 记录。被管理的主机名自身不能同时存在 CNAME。

## 关于其他优选列表

[BestCF](https://bestcf.pages.dev/) 是优选工具和多来源列表的导航页，不是本程序使用的统一数据 API。页面列出多个第三方 TXT、GitHub 文件和随机接口，它们的格式、更新时间和筛选规则各不相同，部分结果还包含普通代理地址、域名或不在 Cloudflare 官方网段内的 IPv4。

当前程序不会直接读取这些链接。即使选择其中带三网标签的列表，也需要单独解析运营商标签、跳过头尾说明行、补充全国线路策略，并继续执行 Cloudflare 官方网段校验。不要只把 `SOURCE` 替换成 BestCF 页面或某个 TXT 链接。需要切换数据源时，应先增加对应格式的测试和拒绝异常数据的逻辑。

## 准备域名与华为云配置

本节使用 `example.com` 和 `cfip.example.com` 演示。请替换为自己的域名，不要直接使用示例值。

### 1. 将域名托管到华为云 DNS

1. 登录自己账号对应的[中国站控制台](https://console.huaweicloud.com/)或[国际站控制台](https://console-intl.huaweicloud.com/)。
2. 打开「云解析服务 DNS」，进入「公网域名」，添加 `example.com`；已存在则直接使用。
3. 如果原来使用其他 DNS 服务，先迁入仍需使用的 A、AAAA、CNAME、MX、TXT 等记录并核对，避免切换后影响网站和邮件。
4. 查看该公网域名实际分配的 NS 服务器，再到域名注册商处将域名的 DNS 服务器改为这些地址。以控制台给出的值为准。

程序只创建或更新解析记录，不会自动添加公网域名或修改注册商的 NS。**华为云 API 写入成功，不代表公网已经使用华为云解析**；NS 委派及缓存更新也必须完成。如果使用单独委派的子域，后文的 Zone ID 应填写该子域对应的公网区域 ID。

### 2. 确定调用区域：HUAWEICLOUD_REGION

公网 DNS 是全局资源，但调用 API 时仍需选择官方指定区域：

| 账号站点 | 本项目应填写的区域 | 区域名称 | 官方依据 |
| --- | --- | --- | --- |
| 华为云中国站 | `cn-north-4` | 华北－北京四 | [中国站公网 DNS API](https://support.huaweicloud.com/api-dns/dns_api_62003.html) |
| 华为云国际站 | `ap-southeast-3` | 亚太－新加坡 | [国际站公网 DNS API](https://support.huaweicloud.com/intl/zh-cn/api-dns/dns_api_62003.html) |

**这里填的是 DNS API 调用区域，与运行程序的 VPS 所在国家或机房无关。** `.env.example` 默认使用国际站值，中国站用户需要修改。

### 3. 创建专用 IAM 用户并授权

建议由管理员在「统一身份认证服务 IAM」中创建一个供本程序使用的 IAM 用户，启用编程访问，并给该用户或其所属用户组授予 DNS 权限。运行程序不需要使用主账号的访问密钥。

| 用途 | 所需主要授权项 |
| --- | --- |
| 查询目标域名的解析记录，执行 `plan` | `dns:recordset:list` |
| 定时更新已有记录，执行 `apply` | 上述查询权限 + `dns:recordset:update` |
| 首次创建缺失线路，执行 `bootstrap` | 上述权限 + `dns:recordset:create`，以及创建接口要求的依赖权限 |
| 在 API Explorer 查询公网 Zone ID | `dns:zone:list`；程序日常同步不需要此项 |

华为云的「角色与策略」和「身份策略」授权模式对依赖权限的说明有差异。创建自定义策略时，应按账号当前使用的授权模式核对官方文档，不能把上表理解为所有场景下完整的策略 JSON：

- [角色与策略：记录集授权项](https://support.huaweicloud.com/api-dns/dns_api_70002.html)
- [身份策略：权限和授权项](https://support.huaweicloud.com/api-dns/Permission.html)
- [创建线路记录集接口及依赖权限](https://support.huaweicloud.com/api-dns/dns_api_64001.html)
- [批量更新线路记录集接口](https://support.huaweicloud.com/api-dns/BatchUpdateRecordSetWithLine.html)

支持资源及条件限制时，将权限收窄到目标 zone，写权限再按目标记录名称和 A 类型限制。身份策略的 `dns:RecordSetNames` 名称条件使用小写、不带末尾点，例如 `cfip.example.com`；`dns:RecordSetTypes` 填 `A`。名称和类型条件不能直接套用于仅支持 zone 范围的列表权限。

也可以由管理员先在控制台建好四组正常、非备用的 A 记录，让程序长期只持有查询和更新权限。**能创建 AK/SK 不等于已经获得 DNS 权限**；访问密钥继承其所属用户的权限。

### 4. 获取访问密钥：AK / SK

| 下载文件中的字段 | 本项目配置 |
| --- | --- |
| Access Key ID，简称 AK | `HUAWEICLOUD_ACCESS_KEY` |
| Secret Access Key，简称 SK | `HUAWEICLOUD_SECRET_KEY` |

获取步骤：

1. 以准备好的 IAM 用户登录控制台，右上角用户名菜单选择「我的凭证」。
2. 左侧选择「访问密钥」，点击「新增访问密钥」。
3. 按页面提示填写描述并完成验证。
4. 创建成功后点击「立即下载」，保存 `credentials.csv`。
5. 打开文件，将 Access Key ID 和 Secret Access Key 分别填入对应配置项。

如果该用户没有控制台登录权限，或账号启用了访问密钥保护，由管理员进入「IAM → 用户 → 目标用户 → 安全设置」，为其新增访问密钥并安全交付。

**SK 只在创建时提供下载，关闭创建成功窗口后无法再次查询。** 访问密钥列表可以查看 AK；SK 丢失时应创建新密钥，替换程序配置并验证后停用旧密钥。不要把 `credentials.csv` 上传到 GitHub 或放进普通源码压缩包。

本程序使用长期 AK/SK，不支持只提供网页登录 Token，也没有接入包含 SecurityToken 的临时凭证流程。

官方说明：[获取 AK/SK](https://support.huaweicloud.com/devg-apisign/api-sign-provide-aksk.html) · [管理员管理 IAM 用户访问密钥](https://support.huaweicloud.com/usermanual-iam/iam_02_0003.html)。

### 5. 获取项目 ID：HUAWEICLOUD_PROJECT_ID

1. 在控制台右上角用户名菜单打开「我的凭证」。
2. 进入「API 凭证」。
3. 在项目列表中找到与 `HUAWEICLOUD_REGION` 一致的区域及其目标项目。
4. 复制该行的「项目 ID」，填入 `HUAWEICLOUD_PROJECT_ID`。

例如，国际站使用 `ap-southeast-3`，就查询这个区域对应的项目。**不要填账号 ID、IAM 用户 ID、企业项目 ID 或项目名称。** 如果同一区域存在多个项目，应确认选中的是当前用户有权访问、用于该 DNS 调用的项目。

SDK 在省略此值时可能尝试自动查询项目；本指南建议明确填写，以便检查区域和权限匹配。

官方说明：[获取项目 ID](https://support.huaweicloud.com/api-dns/dns_api_80007.html)。

### 6. 获取公网区域 ID：DNS_ZONE_ID

Zone ID 标识华为云 DNS 中的整个公网域名区域，例如 `example.com.`。它不是 `cfip.example.com` 某条 A 记录的 Recordset ID。

可以在公网域名详情中查找域名 ID / Zone ID；如果当前控制台页面没有显示，使用官方查询接口获取：

1. 打开自己站点的「查询公网域名列表 ListPublicZones」文档：[中国站](https://support.huaweicloud.com/api-dns/dns_api_62003.html) / [国际站](https://support.huaweicloud.com/intl/zh-cn/api-dns/dns_api_62003.html)。
2. 点击页面的「在线调试」，进入 API Explorer，并登录有查询权限的账号。
3. 选择前面确定的区域，填写查询参数 `type=public`、`name=example.com.`、`search_mode=equal`。将 `example.com.` 替换成要管理的区域名称。
4. 调用这个只读查询接口：`GET /v2/zones`。
5. 在响应的 `zones` 数组中核对 `name`、`zone_type`，复制匹配对象的 `id`。

下面是**结构示意，不是真实可用配置**：

```json
{
  "zones": [
    {
      "id": "这里是要复制的32位ZoneID",
      "name": "example.com.",
      "zone_type": "public"
    }
  ]
}
```

结果为空时，先检查域名是否已添加、登录账号是否正确、区域及查询权限是否匹配。本程序要求 Zone ID 为 32 位十六进制字符串，不要复制域名名称或其他资源 ID。

## 安装程序

以下以 **Debian 12、Python 3.11、root 用户**为例。其他 Linux 发行版请使用对应包管理器安装 Python 3.11、venv、CA 证书、Git 和 logrotate；`dnsutils` 提供后续排查用的 `dig`。已经是 root 时可以省略 `sudo -i`。

```sh
sudo -i
apt-get update
apt-get install -y python3.11 python3.11-venv ca-certificates git dnsutils logrotate
umask 022
```

将仓库克隆到 `/opt/cf-isp-dns`，创建虚拟环境并安装锁定版本的依赖：

```sh
git clone https://github.com/xxvcc/cf-isp-dns.git /opt/cf-isp-dns
cd /opt/cf-isp-dns
/usr/bin/python3.11 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements.txt
```

也可以安装 Releases 提供的版本化源码包，校验和解包方法见[开发与发布](#开发与发布)。首次安装与升级的操作不同：**已有部署请先阅读升级章节，不要直接覆盖正在运行的目录。**

### 只维护一份项目与配置

`/opt/cf-isp-dns` 同时是 Git 项目目录和 systemd 的运行目录。服务每次启动都读取这里的 `.env`，不需要再把配置复制到另一份部署目录。

| 内容 | 位置 |
| --- | --- |
| Git 仓库、程序、虚拟环境与唯一配置 | `/opt/cf-isp-dns`（配置为 `.env`） |
| DNS 恢复快照与同步锁 | `/var/lib/cf-isp-dns` |
| 告警去重、待发消息与历史状态 | `/var/lib/cf-isp-dns-alerts` |
| 告警存储故障兜底的临时状态 | `/run/cf-isp-dns-alerts` |
| 同步与通知应用日志 | `/var/log/cf-isp-dns`（项目内 `logs` 链接可访问） |

如果习惯从 `/root/projects/cf-isp-dns` 进入项目，可以让这个目录路径成为指向 `/opt/cf-isp-dns` 的符号链接。两个入口访问同一份文件；这不是复制，也不是另设一份 `.env`。已有两份目录时，应先暂停两个定时器并等待服务退出，核对源码、配置和虚拟环境，完成备份后再合并，不能直接覆盖尚未核对的目录。

合并后，修改 `.env` 会在服务下次启动时生效；修改程序源码也会直接影响下次运行。**修改、切换版本或升级源码前，应先停止同步与通知定时器，等待相关服务退出，测试通过后再恢复。** 单纯编辑 `.env` 时保留原有内容与 `0600` 权限即可，服务单元未变化时不需要 `daemon-reload`。`RELEASE.json` 是安装包生成的版本清单，留在运行目录但不提交到 Git。

源码和虚拟环境由 root 管理，目录应允许服务用户遍历，源码应允许读取；普通目录 `0755`、源码文件 `0644` 即可。不要把整个项目递归改为 `0600`。虚拟环境应使用系统 Python 创建，避免解释器指向 `/root` 中的 Python；服务的 `ProtectHome=yes` 会阻止访问这些路径。

服务器需要通过 HTTPS 访问 cfhub JSON API、Cloudflare 网段列表和华为云 API；启用通知后还需访问 `api.telegram.org`。程序没有需要对公网开放的监听端口。

## 填写配置文件

在项目目录创建自己的 `.env`，保留已经存在的配置：

```sh
cd /opt/cf-isp-dns
if [ ! -e .env ] && [ ! -L .env ]; then
    (umask 077; set -C; cat .env.example > .env)
fi
test -f .env && test ! -L .env && chown root:root .env && chmod 600 .env
```

用编辑器打开 `/opt/cf-isp-dns/.env`，补全 DNS 和华为凭证的必需项。Telegram 默认关闭，相关空值可暂时保留。以下示例采用国际站区域，中国站需改为 `cn-north-4`：

```dotenv
DNS_HOST=cfip.example.com
# Exact hostname used as a CNAME target when DNS_HOST is a wildcard, for example cf.ff.cd
DNS_ALIAS_HOST=
DNS_ZONE_ID=
DNS_TTL=300
HUAWEICLOUD_REGION=ap-southeast-3
HUAWEICLOUD_PROJECT_ID=
HUAWEICLOUD_ACCESS_KEY=
HUAWEICLOUD_SECRET_KEY=
```

| 配置项 | 如何填写 |
| --- | --- |
| `DNS_HOST` | 完整主机名，例如 `cfip.example.com`，或最左侧单层泛解析 `*.cf.ff.cd`；不能只填 `cfip`，不加 `https://` 或路径 |
| `DNS_ALIAS_HOST` | 可选的精确主机名，例如 `cf.ff.cd`；用于 CNAME 目标，不能填写泛解析。`DNS_HOST` 使用 `*.cf.ff.cd` 时必须填写 `cf.ff.cd` |
| `DNS_ZONE_ID` | 该主机名所属公网区域的 ID，例如 `example.com.` 的 Zone ID |
| `DNS_TTL` | DNS 缓存时间，单位秒；默认 `300`，合法范围 `1–2147483647` |
| `HUAWEICLOUD_REGION` | 按账号站点填写上述固定区域 |
| `HUAWEICLOUD_PROJECT_ID` | 与区域及账号权限匹配的 IAM 项目 ID，建议明确填写 |
| `HUAWEICLOUD_ACCESS_KEY` | 下载文件中的 Access Key ID |
| `HUAWEICLOUD_SECRET_KEY` | 同一对密钥中的 Secret Access Key |
| `LOG_LEVEL` | 默认 `INFO`；可选 `DEBUG`、`INFO`、`WARNING`、`ERROR`，详见应用日志章节 |

使用简单的字面量 `KEY=value` 格式，不写 `export`，不引用其他变量或 shell 命令。AK 和 SK 必须来自同一对有效密钥。

程序读取**环境变量**，不会自动寻找或加载 `.env`：

- 手动运行：按下一节在当前 shell 中加载文件。
- systemd 运行：由系统管理器读取 `/opt/cf-isp-dns/.env` 并传入环境，服务使用动态用户运行。

真实 `.env` 应始终保持 root 所有、`0600` 权限。Git 中只保留空白模板 `.env.example`。

## 首次验证与创建记录

### 1. 加载配置，先进行只读检查

以下命令只加载自己维护的配置文件；`. ./.env` 会按 shell 语法解释文件。

```sh
cd /opt/cf-isp-dns
set -a
. ./.env
set +a
export DNS_STATE_DIR=/var/lib/cf-isp-dns

.venv/bin/python cf_isp_dns.py feed
.venv/bin/python cf_isp_dns.py plan
```

`feed` 获取并校验公开列表，不使用华为凭证。`plan` 读取云端记录并打印预计变化，不修改 DNS；省略子命令时也默认执行 `plan`。

确认输出中的主机名正确。首次尚无记录时，每个主机名通常会看到四条待创建项，其 `id` 为 `null`；已有正确记录时应显示空的 `changes`。`bootstrap` 和 `apply` 会先读取并校验全部配置的主机名，并检查需要使用的恢复快照空间，然后才开始第一个主机的写入。

### 2. 创建缺失线路或同步已有记录

确认计划符合预期后，在**同一个已加载配置的 shell**中执行：

```sh
.venv/bin/python cf_isp_dns.py bootstrap
.venv/bin/python cf_isp_dns.py plan
```

`bootstrap` 会先更新需要变更的已有记录，再创建缺失线路；它会写 DNS，且不是跨多个请求或多个主机的事务。所有主机的预检通过后才进入写入阶段，但华为云 API 仍可能在某个请求或第二个主机失败，因此前面的操作可能已经成功。遇到错误时按 `sync.log` 中的 `host`、`write_started` 和 `dns_verified` 字段逐主机核对云端记录与恢复快照，等待记录恢复 ACTIVE 后再决定是否重跑。

如果已经通过控制台建好四组记录，可以直接执行 `apply`；后续定时任务也只使用这个模式。

| 命令 | 行为 | 是否写入 DNS |
| --- | --- | --- |
| `feed` | 校验并显示公开数据源 | 否 |
| `plan` | 查询云端、显示差异 | 否 |
| `bootstrap` | 更新已有记录，创建缺失线路 | 是，有差异时 |
| `apply` | 仅更新已有记录，缺失线路时报错 | 是，有差异时 |

上游列表如果在两次命令之间更新，第二次 `plan` 仍可能显示新差异，这不一定表示前一次同步失败。

## 启用定时运行

首次记录就绪后，安装服务单元，并先手动启动一次服务验证其实际运行环境：

```sh
cd /opt/cf-isp-dns
install -m 644 deploy/*.service deploy/*.timer /etc/systemd/system/
install -o root -g root -m 644 deploy/cf-isp-dns.logrotate /etc/logrotate.d/cf-isp-dns
logrotate -d /etc/logrotate.d/cf-isp-dns
if [ ! -e logs ] && [ ! -L logs ]; then
    ln -s /var/log/cf-isp-dns logs
fi
systemctl daemon-reload
systemctl start cf-isp-dns.service
systemctl show cf-isp-dns.service -p Result -p ExecMainStatus
journalctl -u cf-isp-dns.service -n 50 --no-pager
```

确认 `Result=success`、`ExecMainStatus=0` 后，启用定时器并设置开机自动启用：

```sh
systemctl enable --now cf-isp-dns.timer
systemctl enable --now logrotate.timer
systemctl is-enabled cf-isp-dns.timer
systemctl list-timers --all cf-isp-dns.timer
```

定时器约每 10 分钟运行，附加 0–30 秒随机延迟，调度精度为 1 秒。程序单次总时限为 150 秒，systemd 的启动时限为 180 秒；负载、网络和停机会影响实际执行时刻。

**这是一次性任务，不是常驻进程。** 服务成功结束后显示 `inactive (dead)` 是正常现象；应检查上次执行结果，以及定时器是否为 `active (waiting)`。不需要对 `cf-isp-dns.service` 执行 `enable`。

## Telegram 故障通知

通知默认关闭。启用后，DNS 进程只记录本地事件，独立的通知任务负责发送；Telegram 超时不会拖住 DNS 更新。程序不会发送正常运行、无变化或普通 IP 更新消息。

### 1. 创建机器人并取得聊天 ID

1. 在 Telegram 打开官方 [@BotFather](https://t.me/BotFather)，发送 `/newbot`，按提示创建一个供本程序使用的机器人，保存得到的 **Bot token**。
2. 打开刚创建的机器人，发送 `/start`。机器人不能主动向从未与它开始聊天的用户发送私信。
3. 获取私聊的 `chat_id`。下面的命令通过隐藏输入读取 token，只显示聊天类型、聊天 ID 和可选主题 ID，不打印消息内容或 token。

**仅对刚创建、尚未交给其他程序的专用机器人执行下面的查询。** 已有 webhook 或轮询程序管理的机器人应从其现有配置获取聊天 ID；不要用额外的 `getUpdates` 干扰消息处理，也不要删除它的 webhook。

```sh
python3 - <<'PY'
import getpass
import json
import re
import urllib.request

token = getpass.getpass('Bot token（隐藏输入）: ')
if not re.fullmatch(r'[0-9]+:[A-Za-z0-9_-]+', token):
    raise SystemExit('Token 格式不正确。')

def call(method):
    request = urllib.request.Request(
        'https://api.telegram.org/bot' + token + '/' + method,
        data=b'{}', headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            result = json.load(response)
    except Exception:
        raise SystemExit('Telegram 请求失败；请检查网络和 Token。') from None
    if result.get('ok') is not True:
        raise SystemExit('Telegram 拒绝了请求；请检查机器人配置。')
    return result['result']

if call('getWebhookInfo').get('url'):
    raise SystemExit('该机器人已设置 webhook，请使用现有配置中的聊天 ID。')
found = set()
for update in call('getUpdates'):
    message = update.get('message', {})
    chat = message.get('chat', {})
    if 'id' in chat:
        found.add((chat.get('type', ''), chat['id'], message.get('message_thread_id')))
for kind, chat_id, thread_id in sorted(found, key=str):
    print('type:', kind, 'chat_id:', chat_id, 'message_thread_id:', thread_id)
if not found:
    print('未找到消息，请先向新机器人发送 /start，再运行查询。')
PY
```

私聊使用对应的 `chat_id`，主题 ID 留空。如果使用自己管理的群组，将机器人加入目标群组并向它发送命令，从该群的更新中取得 ID；主题群还需填写对应的 `message_thread_id`。群 ID 通常为负数，不能去掉负号。

### 2. 填写本地配置并验证发送

在 `/opt/cf-isp-dns/.env` 中设置：

```dotenv
TG_ENABLED=true
TG_BOT_TOKEN=
TG_CHAT_ID=
TG_MESSAGE_THREAD_ID=
TG_FAILURE_THRESHOLD=3
TG_REMINDER_SECONDS=21600
TG_HEARTBEAT_SECONDS=1800
```

补全 token 和聊天 ID；`TG_MESSAGE_THREAD_ID` 仅主题群需要。配置中的空值是占位符，不是可用凭证。文件仍应由 root 所有、权限 `0600`，不要提交到 Git，也不要把含 token 的 API URL 粘贴进终端历史或故障工单。

| 配置项 | 默认值与含义 |
| --- | --- |
| `TG_ENABLED` | `false`；设为 `true` 后启用 |
| `TG_BOT_TOKEN` | BotFather 签发的 token，启用时必填 |
| `TG_CHAT_ID` | 接收消息的私聊或群组 ID，启用时必填 |
| `TG_MESSAGE_THREAD_ID` | 可选；群组主题 ID |
| `TG_FAILURE_THRESHOLD` | `3`；短暂网络故障和并发冲突的连续失败轮数 |
| `TG_REMINDER_SECONDS` | `21600`；同一未恢复故障的提醒间隔，默认 6 小时 |
| `TG_HEARTBEAT_SECONDS` | `1800`；本机任务运行心跳缺失阈值，默认 30 分钟 |

按前文加载自己维护的 `.env` 后，发送一条明确标注为测试的消息：

```sh
cd /opt/cf-isp-dns
set -a
. ./.env
set +a
python3 cf_dns_alerts.py test
```

测试命令只发送通知，不运行同步、不修改 DNS。收到测试消息后启用通知定时器：

```sh
systemctl enable --now cf-isp-dns-alert.timer
systemctl start cf-isp-dns-alert.service
systemctl list-timers --all cf-isp-dns.timer cf-isp-dns-alert.timer
journalctl -u cf-isp-dns-alert.service -u cf-isp-dns-alert-failure.service -n 50 --no-pager
```

通知定时器每分钟检查一次待发消息和本机运行心跳，附加最多 5 秒随机延迟；严重故障不等待累计轮数，但实际投递仍受调度和网络影响。同步失败时的 `OnFailure` 处理会尝试立即发送，并对应用已经记录的同次失败去重。普通发送每次最多处理 3 条消息，单次请求超时 5 秒、整个通知命令上限 25 秒，systemd 上限 30 秒；失败消息保留，后续按退避时间重试，不在一次运行中反复请求。收到 Telegram 限流响应时尊重其重试时间。

### 3. 推送规则与排查

| 事件 | 默认规则 |
| --- | --- |
| 已提交 DNS 写入，但超时、连接中断或回读不一致 | 立即严重告警，明确解析状态待核实 |
| 华为认证/权限错误、必要配置缺失或非法 | 立即告警 |
| 托管记录缺失、重复、禁用、CNAME 或其他冲突 | 立即告警 |
| 数据超过 3 小时有效期、候选超出 Cloudflare 网段、关键分组异常 | 立即告警 |
| 快照、状态目录权限、磁盘或配额异常 | 立即告警，并区分写入前失败和 DNS 已核验后的快照失败 |
| 临时网络故障、接口限流/5xx、持续锁冲突或并发修改 | 连续 3 轮后告警；当前 10 分钟周期下，首次到第三次约 20 分钟 |
| 程序启动失败、异常退出 | systemd 失败处理兜底；已开始写入时按状态不确定处理 |
| 超过 30 分钟没有任务运行心跳 | 本机通知定时器告警 |

同一主机名、同一故障持久去重；持续未恢复时默认每 6 小时提醒一次。曾成功通知的故障，在对应检查证明恢复后发送一条恢复消息。若故障已达到通知条件，但 Telegram 不可用，恢复后会补发一条明确标注“已恢复”的历史故障消息，不会把它当成仍在发生的故障。未达到阈值的短暂失败不发送恢复消息。**成功且没有 DNS 变化也算健康**，不能用“上次 IP 变化时间”判断任务停摆。程序不会因为某个无关检查通过就宣布所有故障恢复。

通知只包含受控的故障摘要、域名、阶段、线路、失败次数和相关时间，不直接发送 SDK 原始异常、响应正文、华为凭证或 Telegram token。先查看 TG 消息中的影响描述：写入前拒绝通常保留现有解析；请求已经发出但未确认时不能假定云端没有变化。DNS API 检查成功也不等于实际业务 HTTP 可用，本项目没有内置业务访问探测。

告警状态位于 `/var/lib/cf-isp-dns-alerts`（目录 `0700`，文件 `0600`），与 DNS 恢复快照分开；`alerts.json` 保存计数、事故和待发消息，`alerts.lock` 和 `delivery.lock` 分别保护状态更新与发送任务。不要删除状态来“清除错误”，也不要提交或公开这些文件。手动诊断和独立部署可设置 `DNS_ALERT_STATE_DIR`；变更路径时必须同步调整 systemd 的环境和 `StateDirectory` 可写目录。

如果磁盘已满或普通告警状态无法读写，独立通知任务会使用 `/run/cf-isp-dns-alerts` 的临时状态尝试发送一条兜底告警，并对重复故障去重。正常状态恢复后会通知恢复。该目录通常位于内存文件系统，目录和文件权限仍为 `0700`/`0600`；服务退出后保留，服务器重启后重建。可通过 `DNS_ALERT_RUNTIME_DIR` 调整，但要同步修改服务的 `RuntimeDirectory`，并选择与普通状态目录故障独立的可写位置。兜底消息只说明告警存储故障，不会推断 DNS 一定没有修改。

本机通知任务使用系统 `/usr/bin/python3` 和标准库，因此 DNS 虚拟环境损坏时仍有机会报告启动故障。但通知源码、共享 `.env` 或两个告警状态目录均不可读取时，兜底本身也可能失效。**整台服务器断电、断网，或者同步与通知定时器同时停用，需要另一台机器或外部心跳服务检测。** 本版本提供本机运行心跳检测，没有自动配置外部服务。

临时维护时先停用两个定时器并等待任务结束，避免计划停机触发心跳通知；完成后恢复启用。只想关闭通知可将 `TG_ENABLED=false`，然后停用 `cf-isp-dns-alert.timer`，DNS 同步照常运行。

## 应用日志

应用日志记录每轮执行的结果和故障经过，便于核对 DNS 是否修改、通知是否送达 Telegram。systemd journal 同时保留这些事件，并继续负责记录启动失败、异常退出等应用尚未来得及记录的情况。

| 文件 | 记录内容 |
| --- | --- |
| `/var/log/cf-isp-dns/sync.log` | 同步开始、数据检查、变更计划、写入与回读结果、最终结果和耗时 |
| `/var/log/cf-isp-dns/notify.log` | 告警入队、发送结果、Telegram 接受发送、失败与重试、恢复消息 |

每行是一条 JSON（JSONL），包含带时区的时间、日志级别、事件名、`run_id`，并按事件附带运行模式、域名、结果、耗时及事故/通知事件标识。一次同步的事件可通过 `run_id` 关联；通知入队和后续投递通过事件标识关联。**告警进入队列不等于已发送；Telegram 接口接受发送也不是用户已读回执。**

同步结果区分写入前失败、已经提交但尚未确认的写入，以及 DNS 已核验成功后发生的本地快照失败。遇到后两种情况，应结合云端记录和快照核实，不能仅按进程退出码推断云端没有变化。日志供排查使用，不替代恢复快照、告警去重状态或待发队列。

默认 `LOG_LEVEL=INFO` 记录正常同步摘要与实际通知活动，不记录每分钟无事发生的通知轮询。需要排查时可临时在 `.env` 改为 `DEBUG`，增加受控的阶段信息；`WARNING` 和 `ERROR` 可减少正常事件。日志只写入经过筛选的字段，不写华为 AK/SK、Bot token、聊天 ID、完整请求或响应，也不直接记录原始异常文本。域名、IP 和运行时间仍可能属于自己的运维信息，请勿公开整份日志。

### 查看与轮转

按安装步骤建立链接后，项目内 `logs` 指向 `/var/log/cf-isp-dns`。以 root 查看：

```sh
cd /opt/cf-isp-dns
tail -n 50 logs/sync.log
tail -F logs/sync.log
# 在另一个终端查看通知日志；第一次实际通知活动后才可能创建该文件
tail -F logs/notify.log
```

`tail -F` 可以在日志轮转后继续跟踪新文件。日志目录由三个服务共同声明的 `LogsDirectory=cf-isp-dns` 管理，目录权限为 `0700`、日志文件为 `0600`。`DynamicUser` 下可能对应 `/var/log/private/cf-isp-dns`，无需手动移动或递归修改动态用户的目录归属。

项目提供 `deploy/cf-isp-dns.logrotate`，由系统现有的 `logrotate.timer` 维护，不新增项目定时器：每天检查，达到 `10 MiB` 时也可轮转，保留最近 30 份归档，旧文件压缩并延迟一轮压缩。**大小阈值只在 logrotate 执行时检查，不是实时硬上限；30 份归档也不保证恰好覆盖 30 天。** 程序每次追加后关闭文件，轮转使用重命名，由应用以当前服务用户新建下一份文件，不使用 `copytruncate` 或固定动态 UID。

```sh
logrotate -d /etc/logrotate.d/cf-isp-dns
systemctl status logrotate.timer --no-pager
```

`-d` 只检查配置，不实际轮转。现有 `logs` 路径如果已是其他目录或链接，应先核对并归档，不要直接覆盖。

### 手动运行与日志故障

服务从 systemd 自动提供的 `LOGS_DIRECTORY` 获取日志目录。手动命令没有该变量或 `DNS_LOG_DIR` 时，仅向标准错误输出日志，原有标准输出仍可用于读取 JSON 结果。测试和独立运行可将 `DNS_LOG_DIR` 设置为专用可写绝对路径；它优先于 `LOGS_DIRECTORY`。生产自定义目录时必须同步调整服务的日志目录与可写路径配置，不能只修改 `.env`。

日志目录不可写、磁盘满或日志锁争用时，文件日志可能缺失。程序只向标准错误/journal 输出限频诊断，不因此改变 DNS 同步结果，也不会递归触发 Telegram 日志故障告警。排查时应同时查看 journal、实际 DNS 状态和持久状态文件。

## 日常维护与故障排查

### 常用检查

```sh
# 同步应用日志及 systemd 运行日志
tail -n 50 /opt/cf-isp-dns/logs/sync.log
journalctl -u cf-isp-dns.service -n 100 --no-pager

# 定时器状态、下次运行时间
systemctl status cf-isp-dns.timer --no-pager
systemctl list-timers --all cf-isp-dns.timer

# 通知任务（启用 Telegram 后）
systemctl status cf-isp-dns-alert.timer --no-pager
journalctl -u cf-isp-dns-alert.service -u cf-isp-dns-alert-failure.service -n 50 --no-pager

# 立即运行一次正式同步；会在有差异时更新 DNS
systemctl start cf-isp-dns.service

# 查询常规解析结果
dig cfip.example.com A
dig example.com NS
```

要直接检查权威结果，使用控制台给出的实际 NS 主机名执行 `dig @实际NS主机名 cfip.example.com A +norecurse`。递归查询可能受旧委派及 TTL 缓存影响，单个查询地点也不能验证全部运营商线路。

修改唯一的 `.env` 后，systemd 会在下次任务启动时重新读取；通过项目目录链接修改的也是同一个文件，手动 shell 则需要重新加载。修改服务或定时器单元后，需要重新安装单元文件并执行 `systemctl daemon-reload`；调整定时器后再执行 `systemctl restart cf-isp-dns.timer`。

### 常见问题

| 现象或错误 | 检查与处理 |
| --- | --- |
| 缺少 `DNS_HOST` 或其他必需配置 | 手动命令没有加载 `.env`，或必需项未填写；按首次验证步骤加载 |
| 认证失败、签名错误、401 | 检查 AK/SK 是否来自同一对、是否有效，账号站点与区域、项目 ID 是否匹配，以及服务器时钟 |
| 403 / 权限不足 | 检查 IAM 用户的查询、更新、创建权限、授权范围及当前授权模式的依赖项；API Explorer 查询 Zone ID 还需 `dns:zone:list` |
| Zone 不存在、查不到域名 | 检查 Zone ID 是否属于当前账号的公网区域，不要误填记录集 ID、账号 ID 或企业项目 ID |
| `Missing record sets` | 四组线路不完整；检查 `plan` 后执行一次 `bootstrap`，或由管理员补建记录 |
| `multiple, inactive or special records require review` | 检查重复线路、非 ACTIVE 状态、备用权重、别名和健康检查；CNAME 冲突也会单独报错 |
| `Record changed/appeared since planning` | 云端被另一任务或控制台修改；确认只保留一个写入者，再重新执行 `plan` |
| 数据源过期、抓取失败、地址校验失败 | 检查网络、系统时钟和上游列表；源数据超过 3 小时或校验失败时程序不会修改 DNS |
| `Incomplete Huawei Cloud record list` | 查询结果不完整，程序主动退出；检查目标主机名记录数量及 API 返回情况 |
| 超时 / `readback did not converge` | 写入可能已发生；先读 `plan` 并检查云端状态与恢复快照，不要假定没有提交 |
| 锁冲突 / `Resource temporarily unavailable` | 同一状态目录已有同步进程；等其结束，不要删除 `sync.lock` 绕过锁 |
| 状态目录或快照权限错误 | 保持状态目录 `0700`、快照和锁 `0600`；让 systemd 管理动态用户归属，不要递归改为其他用户 |
| `Recovery snapshot limit reached` | 先停止定时器并等任务结束，核对未确认快照后归档旧历史，再继续 |
| API 成功但公网结果未变化 | 检查注册商 NS 委派、权威解析和 TTL 缓存；Cloudflare 代理开关也会影响业务域名的实际解析结果 |
| 服务找不到 Python 或权限不足 | 检查固定安装路径、虚拟环境的解释器位置及目录可遍历权限，避免依赖 `/root` 中的 Python |
| 没有收到 Telegram 消息 | 检查 `TG_ENABLED`、token、聊天/主题 ID、是否向机器人发送过 `/start`，以及服务器能否访问 `api.telegram.org`；运行通知测试并查看两个通知 service 的日志 |
| Telegram 限流或发送失败 | 待发消息保留并退避重试；不要连续手动启动通知任务。确认故障仍存在，不要把通知失败误认为 DNS 更新失败 |

## 快照与恢复

默认状态目录为 `/var/lib/cf-isp-dns`，手动命令和定时任务使用同一把本地锁。systemd 的 DynamicUser 可能将其映射到 `/var/lib/private/cf-isp-dns`，这是正常行为。

| 文件 | 用途与保留方式 |
| --- | --- |
| `before-<时间>-<随机值>.json` 或带主机哈希的同类文件 | 每次写入前保存的旧状态；失败、未确认操作及旧版遗留快照不自动删除 |
| `confirmed-before-*.json` | 已成功回读的操作历史，自动保留最近 100 份 |
| `last-before.json` 或 `last-before-<主机哈希>.json` | 最近一次已确认成功操作之前的状态，作为近期恢复参考；多主机模式按主机命名空间分别保存 |
| `sync.lock` | 本地进程锁，不是恢复文件 |

快照总量限制为 1024 个文件、16 MiB，并预留本次写入和确认所需空间。达到限制时，会在修改云端之前退出。没有差异时不新增快照。

恢复或归档前，先停用定时器并确认当前服务已经结束：

```sh
systemctl disable --now cf-isp-dns.timer cf-isp-dns-alert.timer
systemctl show cf-isp-dns.service -p ActiveState -p SubState -p MainPID
systemctl show cf-isp-dns-alert.service cf-isp-dns-alert-failure.service -p ActiveState -p MainPID
```

等待这些服务为 `inactive` 或 `failed`，且 `MainPID=0`，同时确认没有手动同步或通知进程。**停止 timer 不会停止已经运行的 service。** 同步失败还可能触发一次 `OnFailure` 通知处理，应一并等待其退出。

将所需快照与当前云端记录比较，按 zone、主机名、记录 ID 人工恢复地址、TTL 等字段。`bootstrap` 新建的记录不在旧快照中，需要另外核对；程序不会在结果不确定时自动回滚。较旧快照可移到状态目录以外的安全备份位置，未确认快照应先核对结果。

恢复后先运行 `plan`，了解上游列表会带来的下一次变更，再恢复定时器：

```sh
systemctl enable --now cf-isp-dns.timer
# 如果 TG_ENABLED=true，也恢复通知定时器
systemctl enable --now cf-isp-dns-alert.timer
```

测试或独立部署可设置 `DNS_STATE_DIR`，必须使用非空绝对路径。标准 systemd 单元固定使用上述目录，不要只在生产 `.env` 中另设一个不匹配的路径。文件锁无法协调其他服务器或云控制台；创建前复查也无法消除最后读取与提交之间的竞态，必须保持单写入者。

## 升级与迁移服务器

### 在原服务器升级

1. 先阅读目标版本的变更记录，备份现有 `.env`、恢复快照和通知状态。
2. 按上一节停用同步与通知两个定时器，等待正在运行的服务及手动任务结束；旧版本尚无通知单元时只停止已有单元。
3. 用已核对版本的源码更新同一个项目/安装目录；保留 `.git`、真实 `.env`、`logs` 链接和两个持久状态目录，不再维护第二份部署副本。依赖发生变化时，重新创建虚拟环境并按新锁文件安装。不要在旧虚拟环境中随意升级单个依赖。
4. 如果从使用 `/etc/cf-isp-dns.env` 的旧版升级，把原配置安全迁入 `/opt/cf-isp-dns/.env`，核对权限及目标域名，不能用空白模板覆盖。
5. 安装 `deploy/` 内全部 service/timer 单元及 logrotate 配置，按启用定时运行章节检查配置、建立 `logs` 链接并执行 `daemon-reload`。加载配置执行 `plan`，确认后手动启动同步服务，检查结果与应用日志，成功再启用同步定时器和系统 `logrotate.timer`。0.5.0 新增 cfhub 数据校验、双主机同步和 `cf_dns_logging.py` 的相关能力，必须与所有现有模块一同安装，不能只替换 `cf_isp_dns.py`；已有 `.env` 未设置 `LOG_LEVEL` 时默认使用 `INFO`。
6. 需要 Telegram 通知时，按通知章节补全新增的 `TG_*` 配置、验证测试消息并启用通知定时器；保留旧 `alerts.json` 可继续去重和重试，升级本身不需要清空事故状态。

### 迁移到另一台服务器

1. 在新机按安装章节准备相同版本源码和**新的** Python 3.11 虚拟环境，不复制旧 `.venv`；它可能含旧机器的绝对路径和平台相关文件。
2. 通过 SSH/SCP 等安全通道单独传输 `.env`（包括 TG 配置），或为新机签发专用凭证，恢复 root 所有、`0600` 权限。备份和传输时从 `/opt/cf-isp-dns` 实际目录读取文件，不要只传输旧项目入口的目录链接。不要把凭证上传到 GitHub。
3. 在新机加载配置，只执行 `feed` 和 `plan` 核对目标及权限，暂不启动任何 timer，也不运行 `apply/bootstrap`。
4. 在旧机停用同步与通知两个 timer，等所有相关任务结束；如果之前失败或超时，先核对云端是否已有部分变更。
5. 备份旧机恢复快照和告警状态。可以保留 JSON 供恢复参考，但不复制 `sync.lock`、`alerts.lock`、`delivery.lock`、旧动态 UID 权属或整个状态目录符号链接。快照不是新机继续同步的前提。建议新机通知状态从首次健康运行建立，旧事故先人工核对归档；不要同时运行两台机器的通知任务发送重复告警。
6. 在新机安装全部服务单元与 logrotate 配置，重新建立指向新机日志目录的 `logs` 链接，先手动启动同步一次，确认成功后启用同步 timer 与系统 `logrotate.timer`。云端四组记录已存在时直接复用，不需要重新创建。启用 TG 前发送测试消息，确认新机连通 Telegram 后再启用通知 timer。

旧日志如需保留，可单独安全归档；它们不是新机启动必需的状态，不要放进源码包。`logs` 只是本机目录入口，在新机重新建立即可。

始终遵守**先停旧写入者，再启新写入者**。如果修改安装目录，需要同步调整服务单元的 `WorkingDirectory`、`EnvironmentFile` 和 `ExecStart`；保持状态目录与单元的可写目录配置一致。

## 开发与发布

### 运行离线测试

在已安装依赖的源码目录执行：

```sh
.venv/bin/python -m unittest -v
```

测试不需要真实华为或 Telegram 凭证，覆盖输入、同步计划、创建冲突、回读、快照与锁、运行期限、告警去重与重试、恢复、日志安全与故障隔离以及发布归档。Telegram 发送在离线测试中模拟，不会向真实聊天发送消息。发布测试会建立临时 Git 仓库，需要系统已安装 Git。GitHub Actions 在 push 和 pull request 时运行测试。

SDK 当前锁定官方 `huaweicloudsdkcore/huaweicloudsdkdns 3.1.189`，配合 `pymongo 4.18.3`。选择此组合是因为已检查的 SDK `3.1.224` 精确依赖受 CVE-2026-106435 影响的 PyMongo `4.18.2`。后续升级需同时核对 SDK 依赖约束、请求/响应字段及哈希锁文件。

### 制作 GitHub Release 附件

在包含 `.git` 的开发仓库中操作。先更新 `VERSION` 和变更记录，运行测试，审查并提交全部源码变更，再为该提交创建对应的新标签。已发布版本不要移动标签或覆盖原有包。

```sh
release_version=$(cat VERSION)
git tag -a "v$release_version" -m "Release $release_version"
python3 tools/build_release.py --output-dir /tmp/cf-isp-dns-releases
```

发布工具要求工作区干净、版本标签指向当前 HEAD，并拒绝覆盖已有同版本文件。它生成：

- `cf-isp-dns-v<版本>.zip`
- `cf-isp-dns-v<版本>.tar.gz`
- `cf-isp-dns-v<版本>.SHA256SUMS`

两个包都使用 `cf-isp-dns/` 顶层目录，并包含 `RELEASE.json`，记录版本、Git 提交和各源码文件的 SHA-256。将这些文件作为 GitHub Release 附件发布；它们不包含真实配置、虚拟环境、运行快照、告警状态或应用日志。`deploy/cf-isp-dns.logrotate` 是公开的轮转配置，会包含在包内。

### 从 Release 附件安装

下载相同版本的 `.tar.gz` 和 `.SHA256SUMS` 到同一目录，以 `0.5.0` 为例：

```sh
test -f cf-isp-dns-v0.5.0.tar.gz
sha256sum --ignore-missing -c cf-isp-dns-v0.5.0.SHA256SUMS
```

校验文件同时列出 ZIP 和 tar.gz；`--ignore-missing` 用于跳过没有下载的那个包。必须看到自己要使用的 `.tar.gz: OK` 才继续。首次安装且目标目录不存在时：

```sh
test ! -e /opt/cf-isp-dns && tar -xzf cf-isp-dns-v0.5.0.tar.gz -C /opt
```

然后按安装章节创建虚拟环境和配置文件。普通 Git clone、GitHub 的「Download ZIP」及自动生成的「Source code」归档没有这个额外的 `RELEASE.json`，不要把它们与项目发布工具生成的附件混淆。

### 公开仓库中的配置边界

`.gitignore`、`.gitattributes` 和发布工具共同防止通常的误提交及误打包；公开仓库只应包含 `.env.example` 这样的空白模板。不要上传真实 `.env`、`credentials.csv`、私钥、运行快照、告警状态、`logs` 目录/链接或轮转日志，也不要把整个部署目录直接压缩上传。模板中的 Bot token、聊天 ID、主题 ID 必须留空；这些字段和华为凭证都由发布工具检查。

如果密钥曾进入 Git 提交或公开附件，删除文件和添加忽略规则不足以解决泄漏，应立即停用或撤销受影响的密钥，换新后验证，再处理历史文件。
