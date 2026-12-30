<p align="center"><a href="README.md">简体中文</a> | <strong>English</strong></p>

# Cloudflare-SpeedTest

> Cloudflare preferred-IP speed test + Huawei Cloud DDNS + a geek-style web panel, implemented with the Python standard library only — zero third-party dependencies.

## What it is

This project runs on a small ARM home server (e.g. NanoPi R4S / Raspberry Pi) and repeats the following flow:

1. Fetches IPv4 / IPv6 candidate addresses from several third-party preferred-IP lists, grouped by carrier (Telecom / Unicom / Mobile / Multi-line);
2. Fetches all A records already deployed for the public domain (see below) and adds them to the test pool for re-testing;
3. Speed-tests only the local carrier (Unicom) candidates in two stages: Stage 1 TCPing screening, then Stage 2 real HTTPS download tests on only the lowest-latency top N, ranked by a weighted score;
4. Writes the preferred IPs per carrier to Huawei Cloud (international) DNS, with read-back verification;
5. Pushes the DDNS result via Bark;
6. Everything is configured, monitored and managed through a web panel.

Use case: your home broadband is Unicom, and you want Cloudflare preferred IPs automatically synced to your own domain, so visitors from different carriers each resolve to a better IP.

## How it works

### Speed test: two stages + TCPing (no ICMP ping)

This project **does not use ICMP ping**. Latency is measured with TCPing: the Python standard library `socket.create_connection(ip:443)` with a 3-second timeout, measuring TCP connect time. Downloads use the standard library `http.client` over TLS (SNI = test host); no `curl` subprocess is used.

- **Stage 1 (TCPing screening, zero download traffic)**: each Unicom candidate gets `rounds` rounds of TCPing; average latency and loss rate are taken across the rounds. Candidates are eliminated immediately if loss rate exceeds `elim_loss_pct` (default 5%) or average latency exceeds `elim_latency_ms` (default 250 ms).
- **Stage 2 (real speed test)**: only the top `speedtest_count` (default 10) lowest-latency IPv4 and top 10 IPv6 survivors are download-tested, `rounds` rounds each, with a default download size of 10 MB. Streaming downloads record a timeline: sustained throughput is measured on bytes received after first byte + `slowstart_secs` (default 1 second); if the download finishes before the slow-start window ends, it falls back to the average speed over the whole body (excluding TLS handshake time) and the log marks it `fallback`. Larger downloads make the slow-start window actually meaningful (10 MB is on the small side; 20 MB measures steady-state speed better).
- **Weighted score**: Stage 2 results are ranked by this formula, highest first:
  ```
  score = (speed_mbps × 0.7 + (300 − min(latency_ms, 300)) × 0.3) × max(0, 1 − loss_rate × 2)
  ```
  where `speed_mbps` is download speed in Mbps, `latency_ms` is average latency, and `loss_rate` is the loss rate as a fraction from 0 to 1. A loss rate above 50% scores 0, so high-loss IPs are penalized steeply and the resolved IPs stay stable.
- **No colo filtering**: this project does not fetch or use Cloudflare datacenter location (colo) for any filtering, scoring or ranking; results are ranked only on latency, speed and stability.

### Carrier IP selection

- **Unicom (local carrier)**: tested locally and ranked by score descending; the top `preferred_count` (default 3) are kept.
- **Telecom, Mobile, Multi-line (non-Unicom)**: not tested locally. **The first IP from each source list is taken, and this is NOT limited by `preferred_count`.** For example, if 5 sources contain Telecom IPs, 5 Telecom IPs are used for DDNS. The panel settings carry a note explaining this rule.
- **IPv6 without a carrier label defaults to Unicom**: IPv6 addresses from a source that does not distinguish carriers are treated as Unicom and take part in the local test.
- **Preferred count is a maximum**: if it is set to 3 but only 2 IPs are available, only 2 are submitted — no padding, no duplicates; a carrier with 0 IPs is skipped and its old DNS record is left untouched.
- **yx is the union of the three carriers**: `yx.<domain>` default line = Unicom + Telecom + Mobile deduplicated, with a variable total — e.g. Unicom 3 + Telecom 4 + Mobile 4 = 11 IPs; the `yx` Liantong / Dianxin / Yidong lines take their own lists; `cu` / `ct` / `cm` take their own lists; the IPv6 list is written to the AAAA records of `yx` and `ipv6`.

### Fetching IP sources: with retries

- **Fetching with retries**: each IP source is fetched through `_fetch_url_text()`, with up to 3 attempts per source, a 15-second single-attempt timeout, and 2-second / 5-second backoff between attempts. Only transient errors are retried (timeouts, SSL errors, connection errors); HTTP status errors (e.g. 404) are reported after one attempt and not retried. Still pure standard library — no `curl` subprocess.
- **Why retries are needed**: measurements showed the link from some networks to `bestcf.pages.dev` intermittently stalls, with a single-attempt handshake timeout rate of about 40% (the same URL succeeds 1–13 seconds later on the next attempt); with 3 attempts the per-source success rate is about 94% or better. Fetching is slower when retries kick in (about 64 seconds vs about 8 seconds when clean), in exchange for complete data.
- **Bare-IPv6 parsing validation**: bare IPv6 addresses without brackets are validated with `ipaddress` and invalid ones are dropped, not counted; on failure the parser tries stripping a trailing `:` and one `:<digits>` port group before validating (so a port such as `2606:...:443#...` is not merged into the address), and time-like strings such as `12:34:56` are no longer miscounted as IPv6.
- **Logs no longer mangle URLs**: the log function only uppercases standalone carrier words, so `ipv6` and similar words inside a URL / path are shown unchanged (e.g. `vvhan/ipv6.txt` is no longer displayed as `vvhan/IPV6.txt`).

### Already-deployed IPs are re-tested

After fetching the IP sources, the program also queries **all A records** already deployed for the public domain (`yx` / `cu` / `ct` / `cm` prefixed hostnames plus the bare domain, merged into one pool with no carrier split), deduplicates them, and adds the ones not already in the source lists to the Unicom test pool, so good deployed IPs can stay. Queries run in parallel against Cloudflare DoH, Google DoH and the local resolver, each capped at about 8 seconds; a failed query is only logged as a warning and never aborts the run. Some resolvers may answer with non-public fake addresses (e.g. `198.18.0.0/15`); those are filtered out and never enter the test pool.

## Features

- **IP source parsing**: supports the `IP:443#name | carrier | latency | speed` format as well as plain one-IP-per-line lists; IPv4 and IPv6 sources; multiple sources merged and deduplicated. A source line starting with `#` or `//` is a comment and is not fetched.
- **IP source fetching with retries**: up to 3 attempts per source, 15-second single-attempt timeout, 2-second / 5-second backoff, retrying only timeout / SSL / connection errors; bare IPv6 addresses are validated with `ipaddress` before they are counted.
- **Two-stage speed test**: Stage 1 TCPing screening (zero download), Stage 2 real download tests on only the lowest-latency top N — saving traffic while measuring steady-state speed.
- **Weighted scoring**: balances download speed, low latency and stability; high loss is penalized steeply.
- **Deployed-IP re-testing**: the public domain's existing A-record IPs are automatically added to the test pool.
- **Huawei Cloud DDNS**: SDK-HMAC-SHA256 signed calls to the Huawei Cloud DNS API (`dns.ap-southeast-3.myhuaweicloud.com`); records are created if missing and updated if present, then verified by reading them back (TTL and content).
- **Bark push**: after each run, the DDNS result is pushed in the format `DDNS结果：Success/Failure` followed by per-domain IP sections.
- **No-data guard**: if the speed test yields no IP to submit at all, DDNS and the Bark push are both skipped and the run is recorded as failed, with the skip noted in the logs; if only some carriers have data, DDNS runs for the carriers that do.
- **CRON auto-run**: the panel supports 5-field CRON expressions (e.g. `0 */6 * * *` every 6 hours), default every 6 hours, disabled by default.
- **Web panel**: dark theme by default with a light/dark toggle; progress bar with percentage; stop a running test; black-background green-text terminal-style logs; fixed UI words in UPPERCASE (except `Cloudflare` and `NanoPi R4S`); recent results are cleared before each run and an IP can be copied by double-clicking it; DDNS history can be cleared in one click (also deletes the database rows, so numbering restarts at #1); Toast notifications in the top-left corner.
- **TCPing TOP IPV4 # 10**: a module below Recent Results recording the top 10 **IPv4** addresses by Stage 1 TCPing average latency, with columns IP, TEST 01, TEST 02, TEST 03, AVERAGE (max 3 rounds), in the same terminal-list style as Recent Results, double-click an IP to copy; cleared together with the history.
- **Recent Results**: shows only the latest run, with the count decided by `speedtest_count`: IPv4 first, then IPv6, each ranked by score descending (at most `speedtest_count` rows per family).
- **Settings save & load**: all settings (domain, preferred count, concurrency, port, download size, rounds, elimination parameters, speed-test count, slow-start time, toggles, TTL, prefixes, IP sources, credentials, CRON) are persisted in a config file and can be read or changed in the panel at any time.

## Requirements

- Linux (verified on Armbian / Debian; works on ARM64 mini PCs and Raspberry Pi)
- Python 3 (standard library only — no pip, no third-party packages)
- A Huawei Cloud international account (DNS service) and a public domain hosted in Huawei Cloud DNS
- A Bark push token (optional — push is skipped if empty)

## Quick start

```bash
# 1. Copy the code to /opt/cf-optimizer
sudo mkdir -p /opt/cf-optimizer
sudo cp -r app.py static /opt/cf-optimizer/

# 2. Copy the example config and fill in your own values (mode 600 — secrets live here only)
sudo mkdir -p /opt/cf-optimizer/data
sudo cp config.example.json /opt/cf-optimizer/data/config.json
sudo chmod 600 /opt/cf-optimizer/data/config.json
sudo nano /opt/cf-optimizer/data/config.json
# At minimum fill in: domain (your domain), hw_ak, hw_sk, bark_token (optional)

# 3. Install and start the systemd service
sudo cp cf-optimizer.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now cf-optimizer.service

# 4. Open the panel (from your LAN)
# http://192.168.1.100:8080
```

The panel listens on port `8080` by default. LAN-only use is recommended; do not expose it directly to the public internet.

## Configuration

| Key | Default | Description |
| --- | --- | --- |
| `domain` | `example.com` | Public domain (its zone must already exist in Huawei Cloud DNS) |
| `preferred_count` | `3` | Unicom preferred IPs (a maximum — fewer are submitted if fewer are available; does not limit the per-source first IPs for Telecom/Mobile) |
| `concurrency` | `20` | Speed-test concurrency |
| `port` | `443` | TCPing / test port |
| `download_size_mb` | `10` | HTTPS download size per IP per round (MB), 10–20 MB recommended |
| `rounds` | `2` | Test rounds (Stage 1 TCPing and Stage 2 downloads both run this many rounds and average them) |
| `elim_loss_pct` | `5` | Stage 1 elimination loss rate (%, eliminated if exceeded) |
| `elim_latency_ms` | `250` | Stage 1 elimination latency (ms, eliminated if exceeded) |
| `speedtest_count` | `10` | Stage 2 speed-test count (lowest-latency top N per family; also caps Recent Results per family) |
| `slowstart_secs` | `1` | Stage 2 slow-start time (seconds — sustained throughput after first byte + this window) |
| `ipv4_enabled` / `ipv6_enabled` | `true` | Whether to test / submit IPv4 / IPv6 |
| `ttl` | `300` | DNS record TTL (seconds) |
| `prefixes` | `yx/ct/cu/cm/ipv6` | Record prefixes |
| `sources` | see below | IP source URL list |
| `hw_ak` / `hw_sk` | `""` | Huawei Cloud AK / SK (config file only, never in code) |
| `bark_token` | `""` | Bark push token (optional) |
| `ddns_enabled` | `true` | Whether to run DDNS |
| `test_host` | `speed.cloudflare.com` | Download host for the speed test |
| `theme` | `dark` | Panel theme (`dark` / `light`) |
| `cron_enabled` / `cron_expr` | `false` / `0 */6 * * *` | Scheduled auto-run switch and CRON expression |

Default IP sources (all public third-party preferred-IP lists):

```
https://bestcf.pages.dev/uouin/all.txt
https://bestcf.pages.dev/vvhan/ipv4.txt
https://bestcf.pages.dev/wetest/ipv4.txt
https://bestcf.pages.dev/cfyes/ipv4.txt
https://bestcf.pages.dev/vvhan/ipv6.txt
https://bestcf.pages.dev/cfyes/ipv6.txt
```

## DDNS record mapping

Example with domain `example.com` (`yx` default line = union of the three carriers, variable total — e.g. Unicom 3 + Telecom 4 + Mobile 4 = 11 IPs):

| Record | Type | Line | Content |
| --- | --- | --- | --- |
| `yx.example.com` | A | `default_view` | Unicom + Telecom + Mobile deduplicated (variable total) |
| `yx.example.com` | AAAA | `default_view` | IPv6 preferred list |
| `yx.example.com` | A | `Liantong` | Unicom preferred list |
| `yx.example.com` | A | `Dianxin` | Telecom preferred list (first IP per source) |
| `yx.example.com` | A | `Yidong` | Mobile preferred list (first IP per source) |
| `ipv6.example.com` | AAAA | `default_view` | IPv6 preferred list |
| `cu.example.com` | A | `default_view` | Unicom preferred list |
| `ct.example.com` | A | `default_view` | Telecom preferred list (first IP per source) |
| `cm.example.com` | A | `default_view` | Mobile preferred list (first IP per source) |

## Bark push format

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

Push URL: `https://api.day.app/<token>/Cloudflare优选<time>/<body>?group=R4S DDNS`.

## Security notes

- **Secrets belong in the config file only**: `hw_ak`, `hw_sk` and `bark_token` go in `/opt/cf-optimizer/data/config.json` (mode `600` recommended). Never put them in code and never commit them. `.gitignore` already excludes `data/`, `config.json` and `*.db`.
- **Do not expose the panel publicly**: the panel has no login; it is meant for LAN use. If you need remote access, put it behind your own reverse-proxy authentication or Cloudflare Tunnel + Access.
- **Rotate AK/SK regularly**: generate new credentials in Huawei Cloud from time to time and update them in the panel settings.
- **Mind the test traffic**: each run downloads only for the Stage 2 IPs, about `Stage 2 IPs × rounds × download size`; tune the parameters to your bandwidth.

## Notes

- The speeds shown in third-party preferred-IP lists were measured elsewhere and do not represent your local speed; trust the panel's local test results.
- This project does not use colo (datacenter location) for any filtering; results are ranked only on latency, speed and stability.
- Domains and IPs in this README are examples — replace them with your own domain and real test results.
- This project is provided "as is", without warranty of any kind.

## Contact

Questions and feedback via the Telegram two-way bot: [@Drzo_Talk_Bot](https://t.me/Drzo_Talk_Bot)
(Messages are forwarded to me personally; never send passwords, tokens, or other secrets. Replies are best-effort.)

## Disclaimer

- **For personal learning and exchange only**: this is a personal learning project for studying Cloudflare preferred-IP speed testing, DNS synchronization and home-network automation. Do not use it for commercial purposes or large-scale public services.
- **Please follow Cloudflare's terms of use**: by using this project you agree to comply with Cloudflare's Terms of Service, Acceptable Use Policy and related usage rules. Speed tests use only Cloudflare's official public speed-test endpoint `speed.cloudflare.com`; this project does not bypass, forge or abuse any Cloudflare service or API. Please keep the test frequency and download volume reasonable and do not place unnecessary load on Cloudflare's network.
- **Please follow applicable laws and third-party terms**: when using this project, comply with the laws and regulations of your country or region, as well as the terms of Huawei Cloud, third-party IP list providers, Bark and other services involved. Do not use this project for any unlawful purpose, to infringe on others' lawful rights, to circumvent network management, or for any other improper use; any resulting liability is the user's own responsibility.
- **Not affiliated with the vendors**: this project is not affiliated with, sponsored by, endorsed by or otherwise connected to Cloudflare, Huawei Cloud, Bark or any third-party IP list provider. All trademarks and names belong to their respective owners.
- **No guarantee for third-party content**: third-party preferred-IP lists are maintained by their respective providers, who are responsible for their content, accuracy and availability; this project makes no guarantee about them. Speed-test results are for reference only — your real network quality is what you actually experience locally.
- **Provided "as is"**: this project is provided "as is", without any express or implied warranty, including but not limited to merchantability and fitness for a particular purpose. The authors are not liable for any direct or indirect loss arising from its use (including but not limited to DNS misconfiguration, service interruption, traffic costs or account issues). Please make sure you understand how it works and the risks involved before using it, and keep your AK/SK and tokens safe.

## License

[MITNC-1.1](LICENSE) (MIT + No Capture License, source-available, not an OSI open-source license).
