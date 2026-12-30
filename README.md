<p align="center"><strong>简体中文</strong> | <a href="README.en.md">English</a></p>

# Cloudflare-SpeedTest

> Cloudflare 优选 IP 测速 + 华为云 DDNS + 极客风 Web 面板，Python 标准库实现，零第三方依赖。

## 简介

本项目部署在一台家用 ARM 小主机（例如 NanoPi R4S / 树莓派）上，定期完成以下流程：

1. 从多个第三方优选 IP 列表拉取 IPv4 / IPv6 候选地址，按运营商（电信 / 联通 / 移动 / 多线）分类；
2. 拉取公网域名已部署的全部 A 记录（见下），去重后一并加入测试池重新测速；
3. 只对本地运营商（联通）候选做两阶段测速：第一阶段 TCPing 海选，第二阶段只对低延迟的前 N 个做真实 HTTPS 下载测速并加权评分；
4. 选出各运营商优选 IP，写入华为云（国际站）DNS，并做回读校验；
5. 通过 Bark 推送 DDNS 结果；
6. 全部过程通过一个 Web 面板进行设置、查看进度和管理。

适用场景：家里是联通宽带，希望把 Cloudflare 优选 IP 自动同步到自己的域名上，让不同运营商的访客各自解析到较优的 IP。

## 工作原理

### 测速：两阶段 + TCPing（不用 ICMP Ping）

本项目**不使用 ICMP Ping**。延迟全部用 TCPing 测得：Python 标准库 `socket.create_connection(ip:443)`，3 秒超时，测 TCP 建连耗时。下载用标准库 `http.client` 经 TLS 直连（SNI 为测速主机），不调用 `curl` 子进程。

- **第一阶段（TCPing 海选，零下载流量）**：对每个联通候选做 `轮数 ROUNDS` 轮 TCPing，取多轮平均延迟与丢包率。丢包率 > `淘汰丢包 %`（默认 5%）或平均延迟 > `淘汰延迟 ms`（默认 250ms）的直接淘汰。
- **第二阶段（真实测速）**：按平均延迟从低到高，只取前 `测速数量`（默认 10）个 IPv4 和前 10 个 IPv6 跑真实下载，每 IP 做 `轮数 ROUNDS` 轮，下载大小默认 10MB。流式下载会记录时间线：取首字节 + `慢启时间`（默认 1 秒）之后的持续吞吐作为速度；如果下载在慢启窗口结束前就已完成，则回退为整段正文的平均速度（已排除 TLS 握手时间），并在日志中标注 `fallback`。下载越大，慢启窗口越能真正生效（10MB 偏小，20MB 更能测出稳态速度）。
- **综合加权评分**：第二阶段结果按以下公式评分，分数高的排在前面：
  ```
  score = (speed_mbps × 0.7 + (300 − min(latency_ms, 300)) × 0.3) × max(0, 1 − loss_rate × 2)
  ```
  其中 `speed_mbps` 为下载速度（Mbps），`latency_ms` 为平均延迟，`loss_rate` 为丢包率（0–1 的小数）。丢包率超过 50% 时得分为 0，丢包高的 IP 会被断崖式扣分，保证解析出来的 IP 稳定不跳 ping。
- **不使用 colo 筛选**：本项目不抓取、不使用 Cloudflare 数据中心位置（colo）做任何筛选、加分或排序，测速结果只按延迟、速度与稳定性评分。

### 运营商 IP 选取

- **联通（本地运营商）**：本地实测后按评分降序，取前 `优选数量` 个（默认 3）。
- **电信、移动、多线（非联通）**：不做本地测速，**按每个 IP 源取第一个，不受 `优选数量 COUNT` 限制**。例如有 5 个源含电信 IP，就取 5 个电信 IP 做 DDNS。面板设置区有相应提示。
- **无运营商标注的 IPv6 默认联通**：IPv6 源里没有运营商区分的地址，默认归为联通，参与本地测速。
- **优选数量是上限**：设为 3、实际只有 2 个可用时，只提交 2 个，不补位、不重复；某运营商为 0 个时跳过该条记录，保留旧 DNS 记录。
- **yx 为三家并集**：`yx.<域名>` 默认线路 = 联通 + 电信 + 移动的并集（去重），总数是可变的，例如联通 3 + 电信 4 + 移动 4 = 11 个；`yx` 的联通 / 电信 / 移动分线路各取各自的列表；`cu` / `ct` / `cm` 各取各自的列表；IPv6 列表写入 `yx` 与 `ipv6` 的 AAAA 记录。

### IP 源拉取：带重试

- **带重试的拉取**：每个 IP 源通过 `_fetch_url_text()` 拉取，最多尝试 3 次，单次超时 15 秒，失败后等待 2 秒、5 秒再试；只重试超时 / SSL / 连接类临时错误，HTTP 状态错误（如 404）一次就报，不重试。仍是纯标准库实现，不调用 `curl` 子进程。
- **为什么需要重试**：实测发现部分网络到 `bestcf.pages.dev` 的链路会间歇性卡死，单次尝试握手超时率约 40%（同一 URL 下一轮 1–13 秒又能成功）；3 次重试后单个源的成功率约 94% 以上。有重试时拉取阶段会变慢（约 64 秒，干净时约 8 秒），换来的是数据完整。
- **裸 IPv6 解析校验**：无方括号的裸 IPv6 地址会用 `ipaddress` 校验，无效的丢掉不计数；无效时尝试去掉尾部 `:` 和一个 `:<数字>` 端口再校验（防止 `2606:...:443#...` 这种端口被并进地址），像 `12:34:56` 这样的时间字符串不会再被误当成 IPv6。
- **日志不再误改 URL**：日志函数只大写独立的运营商单词，URL / 路径里的 `ipv6` 等词保持原样显示（例如 `vvhan/ipv6.txt` 不再显示成 `vvhan/IPV6.txt`）。

### 已部署 IP 也参与复测

拉取 IP 源之后，程序还会查询公网域名已部署的**全部 A 记录**（`yx` / `cu` / `ct` / `cm` 四个前缀域名加裸域名，合并为一个池，不按运营商分线路），去重后把其中不在源列表里的 IP 加入联通测试池重新测速，表现好的可以留下来。查询使用 Cloudflare DoH、Google DoH 与本地解析器并行进行，单个查询约 8 秒超时；任一查询失败只记警告，不中断运行。部分解析器可能返回 `198.18.0.0/15` 等非公网假地址，这类地址会被过滤，永不进入测试池。

## 功能

- **IP 源解析**：支持 `IP:443#名称 | 运营商 | 延迟 | 速度` 格式，也支持每行一个 IP 的纯列表；支持 IPv4 与 IPv6 源；多个源合并去重。IP 源每行以 `#` 或 `//` 开头表示注释，不拉取该源。
- **IP 源拉取带重试**：每个源最多 3 次尝试、单次 15 秒超时、失败退避 2 秒 / 5 秒，只重试超时 / SSL / 连接错误；裸 IPv6 地址经 `ipaddress` 校验后才计入。
- **两阶段测速**：第一阶段 TCPing 海选（零下载），第二阶段只对低延迟前 N 个做真实下载测速，省流量的同时测出稳态速度。
- **加权评分**：兼顾下载速度、低延迟与稳定性，丢包率高直接断崖扣分。
- **已部署 IP 复测**：公网域名现有的 A 记录 IP 会自动加入测试池。
- **华为云 DDNS**：SDK-HMAC-SHA256 签名调用华为云 DNS API（`dns.ap-southeast-3.myhuaweicloud.com`），记录不存在时创建、存在时更新，写完后回读校验 TTL 与记录内容。
- **Bark 推送**：每次运行结束后推送 DDNS 结果，格式为 `DDNS结果：Success/Failure` + 各域名分节 IP 列表。
- **无数据保护**：测速后没有任何 IP 可提交时，不执行 DDNS、不推送 Bark，运行记为失败并在日志中写明；只有部分运营商有数据时，只为有数据的运营商做 DDNS。
- **CRON 自动运行**：面板支持 5 字段 CRON 表达式（如 `0 */6 * * *` 每 6 小时），默认每 6 小时，默认关闭。
- **Web 面板**：深色默认、可切换浅色；进度条 + 百分比；支持中途终止检测；黑底绿字终端风日志；固定界面文字大写（`Cloudflare`、`NanoPi R4S` 除外）；最近结果每次运行前清空，双击 IP 复制到剪贴板；DDNS 历史支持一键清除（同时删除数据库记录，编号从 #1 重新开始）；Toast 通知位于左上角。
- **TCPing TOP IPV4 # 10**：位于最近结果下方的模块，记录第一阶段 TCPing 平均延迟最低的前 10 个 **IPv4**，列为 IP、TEST 01、TEST 02、TEST 03、平均值（最多 3 轮），与最近结果同款终端列表样式，双击 IP 可复制；清除记录时同步清空。
- **最近结果**：只显示最新一次运行的结果，数量按 `测速数量` 决定：IPv4 在前、IPv6 在后，各自按评分降序（每族最多 `测速数量` 条）。
- **参数保存与读取**：所有设置（域名、优选数量、并发、端口、下载大小、轮数、淘汰参数、测速数量、慢启时间、开关、TTL、前缀、IP 源、密钥、CRON）都保存在配置文件中，面板可随时读取和修改。

## 环境要求

- Linux（已在 Armbian / Debian 上验证，ARM64 小主机、树莓派均可）
- Python 3（仅用标准库，无需 pip、无需安装任何第三方包）
- 一个华为云国际站账号（DNS 服务），以及一个已托管在华为云 DNS 的公网域名
- Bark 推送 Token（可选，不填则跳过推送）

## 快速开始

```bash
# 1. 复制代码到 /opt/cf-optimizer
sudo mkdir -p /opt/cf-optimizer
sudo cp -r app.py static /opt/cf-optimizer/

# 2. 复制示例配置并填入自己的值（600 权限，密钥只放这里）
sudo mkdir -p /opt/cf-optimizer/data
sudo cp config.example.json /opt/cf-optimizer/data/config.json
sudo chmod 600 /opt/cf-optimizer/data/config.json
sudo nano /opt/cf-optimizer/data/config.json
# 至少填写：domain（你的域名）、hw_ak、hw_sk、bark_token（可选）

# 3. 安装并启动 systemd 服务
sudo cp cf-optimizer.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now cf-optimizer.service

# 4. 打开面板（局域网内）
# http://192.168.1.100:8080
```

面板端口默认为 `8080`，仅建议局域网访问，不要直接暴露到公网。

## 配置说明

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `domain` | `example.com` | 公网域名（须已在华为云 DNS 建好 Zone） |
| `preferred_count` | `3` | 联通优选数量（上限，实际不足时按实际提交；不限制电信/移动的按源取首数量） |
| `concurrency` | `20` | 测速并发数 |
| `port` | `443` | TCPing / 测速端口 |
| `download_size_mb` | `10` | 每个 IP 每轮 HTTPS 下载大小（MB），建议 10–20MB |
| `rounds` | `2` | 测速轮数（第一阶段 TCPing 与第二阶段下载都跑满该轮数取平均） |
| `elim_loss_pct` | `5` | 第一阶段淘汰丢包率（%，超过即淘汰） |
| `elim_latency_ms` | `250` | 第一阶段淘汰延迟（ms，超过即淘汰） |
| `speedtest_count` | `10` | 第二阶段测速数量（每族取低延迟前 N 个；也决定最近结果每族最多显示条数） |
| `slowstart_secs` | `1` | 第二阶段慢启时间（秒，取首字节后该时间之后的持续吞吐） |
| `ipv4_enabled` / `ipv6_enabled` | `true` | 是否测试 / 提交 IPv4 / IPv6 |
| `ttl` | `300` | DNS 记录 TTL（秒） |
| `prefixes` | `yx/ct/cu/cm/ipv6` | 各记录前缀 |
| `sources` | 见下 | IP 源 URL 列表 |
| `hw_ak` / `hw_sk` | `""` | 华为云 AK / SK（只存配置文件，不进代码） |
| `bark_token` | `""` | Bark 推送 Token（可选） |
| `ddns_enabled` | `true` | 是否执行 DDNS |
| `test_host` | `speed.cloudflare.com` | 测速下载主机 |
| `theme` | `dark` | 面板主题（`dark` / `light`） |
| `cron_enabled` / `cron_expr` | `false` / `0 */6 * * *` | 定时自动运行开关与 CRON 表达式 |

默认 IP 源（均为公开的第三方优选列表）：

```
https://bestcf.pages.dev/uouin/all.txt
https://bestcf.pages.dev/vvhan/ipv4.txt
https://bestcf.pages.dev/wetest/ipv4.txt
https://bestcf.pages.dev/cfyes/ipv4.txt
https://bestcf.pages.dev/vvhan/ipv6.txt
https://bestcf.pages.dev/cfyes/ipv6.txt
```

## DDNS 记录映射

以域名 `example.com` 为例（`yx` 默认线路为三家并集，总数可变，例如联通 3 + 电信 4 + 移动 4 = 11 个 IP）：

| 记录 | 类型 | 线路 | 内容 |
| --- | --- | --- | --- |
| `yx.example.com` | A | `default_view` | 联通 + 电信 + 移动的并集（去重，总数可变） |
| `yx.example.com` | AAAA | `default_view` | IPv6 优选列表 |
| `yx.example.com` | A | `Liantong` | 联通优选列表 |
| `yx.example.com` | A | `Dianxin` | 电信优选列表（按源取首） |
| `yx.example.com` | A | `Yidong` | 移动优选列表（按源取首） |
| `ipv6.example.com` | AAAA | `default_view` | IPv6 优选列表 |
| `cu.example.com` | A | `default_view` | 联通优选列表 |
| `ct.example.com` | A | `default_view` | 电信优选列表（按源取首） |
| `cm.example.com` | A | `default_view` | 移动优选列表（按源取首） |

## Bark 推送格式

```
DDNS结果：Success
[优选域名 yx.example.com]
104.16.0.1
104.16.0.2
...
[电信优选 ct.example.com]
104.16.0.3
...
```

推送地址：`https://api.day.app/<token>/Cloudflare优选<时间>/<正文>?group=R4S DDNS`。

## 安全注意事项

- **密钥只放配置文件**：`hw_ak`、`hw_sk`、`bark_token` 只写在 `/opt/cf-optimizer/data/config.json`（建议 `chmod 600`），不要写进代码、不要提交到 Git。`.gitignore` 已排除 `data/`、`config.json`、`*.db`。
- **面板不要暴露到公网**：本面板无登录鉴权，仅供局域网使用；如需远程访问，请自行加一层反向代理鉴权或 Cloudflare Tunnel + Access。
- **定期轮换 AK/SK**：建议在华为云定期更换 AK/SK，并在面板设置中更新。
- **注意测速流量**：每次运行只对第二阶段的前 N 个 IP 做下载测试，下载量约为 `第二阶段 IP 数 × 轮数 × 下载大小`，请根据自家带宽调整参数。

## 说明

- 本项目使用第三方优选 IP 列表仅作候选来源，列表标注的速度是别处测得的，不代表你本地的实际速度；本地实测结果以面板为准。
- 本项目不使用 colo（数据中心位置）做任何筛选，测速结果只按延迟、速度与稳定性评分。
- 面板中的域名、IP 均为示例值，请替换为你自己的域名与实际测速结果。
- 本项目按“原样”提供，不附带任何保证。

## 联系方式

问题与反馈可通过 Telegram 双向机器人联系：[@Drzo_Talk_Bot](https://t.me/Drzo_Talk_Bot)
（消息会转发给我本人；请勿发送密码、Token 等敏感信息。回复不保证时效。）

## 免责声明

- **仅供个人学习与交流**：本项目是个人学习项目，用于研究 Cloudflare 优选 IP 测速、DNS 同步与家庭网络自动化，请勿用于任何商业用途或大规模对外服务。
- **请遵守 Cloudflare 使用规范**：使用本项目即表示你同意遵守 Cloudflare 的服务条款（Terms of Service）、可接受使用政策（Acceptable Use Policy）及相关使用规范。本项目测速仅使用 Cloudflare 官方公开的测速端点 `speed.cloudflare.com`，不绕过、不伪造、不滥用 Cloudflare 的任何服务与接口，请合理控制测速频率与下载量，不要对 Cloudflare 网络造成不必要的负担。
- **请遵守法律法规与第三方条款**：使用本项目时请遵守你所在国家 / 地区的法律法规，以及华为云、第三方 IP 列表提供方、Bark 等相关服务的服务条款。不要将本项目用于违反法律法规、侵犯他人合法权益、规避网络管理或任何不当用途，由此产生的责任由使用者自行承担。
- **与相关厂商无关**：本项目与 Cloudflare、华为云、Bark 及各第三方 IP 列表提供方无任何隶属、赞助、合作或认可关系，各方商标与名称归各自所有者所有。
- **第三方内容不作保证**：第三方优选 IP 列表由各自提供方维护，其内容、准确性与可用性由提供方负责，本项目不对其作任何保证；测速结果仅供参考，实际网络质量以你本地的真实体验为准。
- **按“原样”提供**：本项目按“原样”提供，不附带任何明示或默示保证，包括但不限于适销性与适用性。因使用本项目造成的任何直接或间接损失（包括但不限于 DNS 配置错误、服务中断、流量费用、账号问题），作者不承担责任。请在充分理解原理与风险后再使用，并妥善保管好自己的 AK/SK 与 Token。

## License

[MITNC-1.1](LICENSE)（MIT + No Capture License，source-available，非 OSI 开源许可）。
