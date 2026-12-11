# Cloudflare-SpeedTest

> Cloudflare 优选 IP 测速 + 华为云 DDNS + 极客风 Web 面板，Python 标准库实现，零第三方依赖。

[English](README_EN.md)

## 简介

本项目部署在一台家用 ARM 小主机（例如 NanoPi R4S / 树莓派）上，定期完成以下流程：

1. 从多个第三方优选 IP 列表拉取 IPv4 / IPv6 候选地址，按运营商（电信 / 联通 / 移动 / 多线）分类；
2. 只对本地运营商（联通）候选做真实测速：ping 延迟、TCP 建连、HTTPS 下载；
3. 选出各运营商优选 IP，写入华为云（国际站）DNS，并做回读校验；
4. 通过 Bark 推送 DDNS 结果；
5. 全部过程通过一个 Web 面板进行设置、查看进度和管理。

适用场景：家里是联通宽带，希望把 Cloudflare 优选 IP 自动同步到自己的域名上，让不同运营商的访客各自解析到较优的 IP。

## 功能

- **IP 源解析**：支持 `IP:443#名称 | 运营商 | 延迟 | 速度` 格式，也支持每行一个 IP 的纯列表；支持 IPv4 与 IPv6 源；多个源合并去重。IP 源每行以 `#` 或 `//` 开头表示注释，不拉取该源。
- **仅测本地运营商**：只对联通候选做本地测速（ping 延迟 / 丢包、TCP 443 建连、`curl --resolve` 到 `speed.cloudflare.com` 的 HTTPS 下载），按下载速度降序、延迟升序排序，取前 N 个。
- **其他运营商取首 N 个**：电信、移动、多线不做本地测速，直接取各源排序后的前 N 个（N = 优选数量）。
- **无运营商标注的 IPv6 默认联通**：IPv6 源里没有运营商区分的地址，默认归为联通。
- **优选数量是上限**：设为 3、实际只有 2 个可用时，只提交 2 个，不补位、不重复；某运营商为 0 个时跳过该条记录，保留旧 DNS 记录。
- **yx 为三家并集**：`yx.<域名>` 默认线路 = 联通 + 电信 + 移动的并集（去重，例如 3+3+3=9 个）；`yx` 的联通 / 电信 / 移动分线路各取各自的 3 个；`cu` / `ct` / `cm` 各取 3 个；IPv6 列表写入 `yx` 与 `ipv6` 的 AAAA 记录。
- **华为云 DDNS**：SDK-HMAC-SHA256 签名调用华为云 DNS API（`dns.ap-southeast-3.myhuaweicloud.com`），记录不存在时创建、存在时更新，写完后回读校验 TTL 与记录内容。
- **Bark 推送**：每次运行结束后推送 DDNS 结果，格式为 `DDNS结果：Success/Failure` + 各域名分节 IP 列表。
- **无数据保护**：测速后没有任何 IP 可提交时，不执行 DDNS、不推送 Bark，运行记为失败并在日志中写明。
- **CRON 自动运行**：面板支持 5 字段 CRON 表达式（如 `0 */6 * * *` 每 6 小时），默认每 6 小时，默认关闭。
- **Web 面板**：深色默认、可切换浅色；进度条 + 百分比；支持中途终止检测；黑底绿字终端风日志；固定界面文字大写（`Cloudflare`、`NanoPi R4S` 除外）；最近结果每次运行前清空，双击 IP 复制到剪贴板；DDNS 历史支持一键清除（同时删除数据库记录，编号从 #1 重新开始）；Toast 通知位于左上角。
- **参数保存与读取**：所有设置（域名、优选数量、并发、端口、下载大小、轮数、开关、TTL、前缀、IP 源、密钥、CRON）都保存在配置文件中，面板可随时读取和修改。

## 环境要求

- Linux（已在 Armbian / Debian 上验证，ARM64 小主机、树莓派均可）
- Python 3（仅用标准库，无需 pip、无需安装任何第三方包）
- `curl`、`ping`（测速使用）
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
| `preferred_count` | `3` | 每运营商优选数量（上限，实际不足时按实际提交） |
| `concurrency` | `20` | 测速并发数 |
| `port` | `443` | 测速端口 |
| `download_size_mb` | `3` | 每个 IP 每轮 HTTPS 下载大小（MB） |
| `rounds` | `2` | 测速轮数 |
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

以域名 `example.com`、优选数量 3 为例（`yx` 默认线路为三家并集 9 个 IP）：

| 记录 | 类型 | 线路 | 内容 |
| --- | --- | --- | --- |
| `yx.example.com` | A | `default_view` | 联通 3 + 电信 3 + 移动 3（去重） |
| `yx.example.com` | AAAA | `default_view` | IPv6 优选列表 |
| `yx.example.com` | A | `Liantong` | 联通前 3 |
| `yx.example.com` | A | `Dianxin` | 电信前 3 |
| `yx.example.com` | A | `Yidong` | 移动前 3 |
| `ipv6.example.com` | AAAA | `default_view` | IPv6 优选列表 |
| `cu.example.com` | A | `default_view` | 联通前 3 |
| `ct.example.com` | A | `default_view` | 电信前 3 |
| `cm.example.com` | A | `default_view` | 移动前 3 |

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
- **注意测速流量**：每次运行会对每个联通候选做多轮下载测试，下载量约为 `候选数 × 轮数 × 下载大小`，请根据自家带宽调整参数。

## 说明

- 本项目使用第三方优选 IP 列表仅作候选来源，列表标注的速度是别处测得的，不代表你本地的实际速度；本地实测结果以面板为准。
- 面板中的域名、IP 均为示例值，请替换为你自己的域名与实际测速结果。
- 本项目按“原样”提供，不附带任何保证。

## 免责声明

- **仅供个人学习与交流**：本项目是个人学习项目，用于研究 Cloudflare 优选 IP 测速、DNS 同步与家庭网络自动化，请勿用于任何商业用途或大规模对外服务。
- **请遵守 Cloudflare 使用规范**：使用本项目即表示你同意遵守 Cloudflare 的服务条款（Terms of Service）、可接受使用政策（Acceptable Use Policy）及相关使用规范。本项目测速仅使用 Cloudflare 官方公开的测速端点 `speed.cloudflare.com`，不绕过、不伪造、不滥用 Cloudflare 的任何服务与接口，请合理控制测速频率与下载量，不要对 Cloudflare 网络造成不必要的负担。
- **请遵守法律法规与第三方条款**：使用本项目时请遵守你所在国家 / 地区的法律法规，以及华为云、第三方 IP 列表提供方、Bark 等相关服务的服务条款。不要将本项目用于违反法律法规、侵犯他人合法权益、规避网络管理或任何不当用途，由此产生的责任由使用者自行承担。
- **与相关厂商无关**：本项目与 Cloudflare、华为云、Bark 及各第三方 IP 列表提供方无任何隶属、赞助、合作或认可关系，各方商标与名称归各自所有者所有。
- **第三方内容不作保证**：第三方优选 IP 列表由各自提供方维护，其内容、准确性与可用性由提供方负责，本项目不对其作任何保证；测速结果仅供参考，实际网络质量以你本地的真实体验为准。
- **按“原样”提供**：本项目按“原样”提供，不附带任何明示或默示保证，包括但不限于适销性与适用性。因使用本项目造成的任何直接或间接损失（包括但不限于 DNS 配置错误、服务中断、流量费用、账号问题），作者不承担责任。请在充分理解原理与风险后再使用，并妥善保管好自己的 AK/SK 与 Token。

## License

MIT — 详见 [LICENSE](LICENSE)。
