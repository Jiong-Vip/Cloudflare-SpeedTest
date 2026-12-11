#!/usr/bin/env python3
# Cloudflare 优选 IP + DDNS 面板 (R4S, Python stdlib only)
# 部署: /opt/cf-optimizer/app.py, 数据: /opt/cf-optimizer/data/
# 端口: 8080, 仅局域网访问, 不要暴露到公网.
# 密钥 (HW_AK/HW_SK/Bark token) 只存在 data/config.json (600), 绝不打印到日志.
import json, os, re, sqlite3, threading, time, hashlib, hmac, socket, ssl, http.client
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.request import Request, urlopen
from urllib.parse import quote, urlencode
from urllib.error import URLError, HTTPError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
DB_PATH = os.path.join(DATA_DIR, "results.db")
STATIC_DIR = os.path.join(BASE_DIR, "static")
PORT = 8080
HW_ENDPOINT = "https://dns.ap-southeast-3.myhuaweicloud.com"
HW_HOST = "dns.ap-southeast-3.myhuaweicloud.com"

NEW_SOURCES = [
    "https://bestcf.pages.dev/uouin/all.txt",
    "https://bestcf.pages.dev/vvhan/ipv4.txt",
    "https://bestcf.pages.dev/wetest/ipv4.txt",
    "https://bestcf.pages.dev/cfyes/ipv4.txt",
    "https://bestcf.pages.dev/vvhan/ipv6.txt",
    "https://bestcf.pages.dev/cfyes/ipv6.txt",
]
OLD_SOURCES = [
    "https://bestcf.pages.dev/uouin/all.txt",
    "https://bestcf.pages.dev/vvhan/ipv4.txt",
]

DEFAULT_CONFIG = {
    "domain": "example.com",
    "preferred_count": 3,
    "concurrency": 20,
    "port": 443,
    "download_size_mb": 10,
    "elim_loss_pct": 5,
    "elim_latency_ms": 250,
    "speedtest_count": 10,
    "slowstart_secs": 1,
    "rounds": 2,
    "ipv4_enabled": True,
    "ipv6_enabled": True,
    "ttl": 300,
    "prefixes": {"yx": "yx", "ct": "ct", "cu": "cu", "cm": "cm", "ipv6": "ipv6"},
    "sources": list(NEW_SOURCES),
    "hw_ak": "",
    "hw_sk": "",
    "bark_token": "",
    "ddns_enabled": True,
    "test_host": "speed.cloudflare.com",
    "theme": "dark",
    "cron_enabled": False,
    "cron_expr": "0 */6 * * *",
}
SECRET_FIELDS = ("hw_ak", "hw_sk", "bark_token")
CARRIER_MAP = {"电信": "ctcc", "联通": "cucc", "移动": "cmcc", "多线": "bgp", "BGP": "bgp", "bgp": "bgp"}
CARRIER_LABEL = {"ctcc": "电信", "cucc": "联通", "cmcc": "移动", "bgp": "多线/BGP", "ipv6": "IPv6"}
CARRIERS = ("ctcc", "cucc", "cmcc", "bgp")

_cfg_lock = threading.Lock()
_run_lock = threading.Lock()
stop_event = threading.Event()
run_state = {"status": "idle", "phase": "", "progress": 0, "run_id": None,
             "logs": [], "summary": None, "started_at": None, "next_run": None,
             "tcping_top": None}
cron_state = {"last_fire_minute": None}

# NOTE: do not match inside URLs/paths (e.g. .../vvhan/ipv6.txt): a carrier
# word preceded by "/" or "." or followed by "." belongs to a URL, not a label.
_CARRIER_WORD_RE = re.compile(r"(?<![/.\w])(unicom|telecom|mobile|cucc|ctcc|cmcc|bgp|ipv6)(?![\w.])", re.I)

def _upper_carriers(s):
    return _CARRIER_WORD_RE.sub(lambda m: m.group(0).upper(), str(s))

def log_msg(msg):
    msg = _upper_carriers(msg)
    ts = datetime.now().strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    with _run_lock:
        run_state["logs"].append(line)
        if len(run_state["logs"]) > 500:
            run_state["logs"] = run_state["logs"][-500:]
    print(line, flush=True)

def load_config():
    os.makedirs(DATA_DIR, exist_ok=True)
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH) as f:
                saved = json.load(f)
            for k, v in saved.items():
                if k == "prefixes" and isinstance(v, dict):
                    cfg["prefixes"].update(v)
                else:
                    cfg[k] = v
        except Exception as e:
            print(f"load config failed: {e}", flush=True)
    # migrate old 2-source list to the new 6-source list
    if cfg.get("sources") == OLD_SOURCES:
        cfg["sources"] = list(NEW_SOURCES)
    if cfg.get("theme") not in ("dark", "light"):
        cfg["theme"] = "dark"
    if not (cfg.get("cron_expr") or "").strip():
        cfg["cron_expr"] = "0 */6 * * *"
    return cfg

def save_config(cfg):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, CONFIG_PATH)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except Exception:
        pass

def masked_config(cfg):
    out = json.loads(json.dumps(cfg))
    for k in SECRET_FIELDS:
        out[k] = "***" if cfg.get(k) else ""
    return out

def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS runs(
        id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT, finished_at TEXT,
        status TEXT, duration_s REAL, candidates INTEGER, tested INTEGER,
        summary TEXT, ddns_result TEXT, bark_status TEXT, error TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS results(
        id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER, ip TEXT, version INTEGER,
        carrier TEXT, latency_ms REAL, loss_pct REAL, speed_bps REAL, rounds_ok INTEGER,
        rounds_total INTEGER, score REAL)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS ddns_history(
        id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER, record_name TEXT,
        record_type TEXT, line TEXT, ips TEXT, status TEXT, verified INTEGER,
        record_id TEXT, message TEXT, ts TEXT)""")
    con.commit(); con.close()

def db_insert_run(started_at):
    con = sqlite3.connect(DB_PATH); cur = con.cursor()
    cur.execute("INSERT INTO runs(started_at,status) VALUES(?,?)", (started_at, "running"))
    rid = cur.lastrowid; con.commit(); con.close(); return rid

def db_finish_run(rid, finished_at, status, duration, candidates, tested, summary, ddns_result, bark_status, error):
    con = sqlite3.connect(DB_PATH); cur = con.cursor()
    cur.execute("""UPDATE runs SET finished_at=?,status=?,duration_s=?,candidates=?,tested=?,
        summary=?,ddns_result=?,bark_status=?,error=? WHERE id=?""",
        (finished_at, status, duration, candidates, tested,
         json.dumps(summary, ensure_ascii=False), ddns_result, bark_status, error, rid))
    con.commit(); con.close()

def db_insert_result(rid, r):
    con = sqlite3.connect(DB_PATH); cur = con.cursor()
    cur.execute("""INSERT INTO results(run_id,ip,version,carrier,latency_ms,loss_pct,speed_bps,
        rounds_ok,rounds_total,score) VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (rid, r["ip"], r["version"], r["carrier"], r.get("latency_ms"),
         r.get("loss_pct"), r.get("speed_bps"), r.get("rounds_ok"), r.get("rounds_total"),
         r.get("score")))
    con.commit(); con.close()

def db_insert_ddns(rid, rec):
    con = sqlite3.connect(DB_PATH); cur = con.cursor()
    cur.execute("""INSERT INTO ddns_history(run_id,record_name,record_type,line,ips,status,verified,
        record_id,message,ts) VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (rid, rec["name"], rec["type"], rec["line"], json.dumps(rec["ips"], ensure_ascii=False),
         rec["status"], 1 if rec.get("verified") else 0, rec.get("record_id", ""), rec.get("message", ""),
         datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    con.commit(); con.close()

def db_clear_results():
    con = sqlite3.connect(DB_PATH); cur = con.cursor()
    cur.execute("DELETE FROM results")
    try:
        cur.execute("DELETE FROM sqlite_sequence WHERE name='results'")
    except Exception:
        pass
    con.commit(); con.close()

def db_clear_history():
    con = sqlite3.connect(DB_PATH); cur = con.cursor()
    cur.execute("DELETE FROM ddns_history")
    cur.execute("DELETE FROM runs")
    cur.execute("DELETE FROM results")
    # reset AUTOINCREMENT so the next record is #1 again
    try:
        cur.execute("DELETE FROM sqlite_sequence WHERE name IN ('runs','ddns_history','results')")
    except Exception:
        pass
    con.commit(); con.close()

# ---------------- cron ----------------
def _cron_field_ok(field, lo, hi):
    if field == "*":
        return True
    for part in field.split(","):
        part = part.strip()
        if not part:
            return False
        step = None
        if "/" in part:
            base, step_s = part.split("/", 1)
            if not step_s.isdigit() or int(step_s) < 1:
                return False
            step = int(step_s)
            part = base
        if part == "*":
            if step is None:
                return True
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            if not (a.isdigit() and b.isdigit()):
                return False
            if not (lo <= int(a) <= hi and lo <= int(b) <= hi and int(a) <= int(b)):
                return False
        else:
            if not part.isdigit():
                return False
            if not (lo <= int(part) <= hi):
                return False
    return True

def cron_validate(expr):
    expr = (expr or "").strip()
    if not expr:
        return False, "CRON 表达式为空"
    parts = expr.split()
    if len(parts) != 5:
        return False, "CRON 需要 5 个字段: 分 时 日 月 周"
    ranges = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
    for field, (lo, hi) in zip(parts, ranges):
        if not _cron_field_ok(field, lo, hi):
            return False, f"CRON 字段无效: {field}"
    return True, ""

def _cron_match(field, value, lo, hi):
    if field == "*":
        return True
    for part in field.split(","):
        part = part.strip()
        step = 1
        if "/" in part:
            base, step_s = part.split("/", 1)
            step = int(step_s)
            part = base
        else:
            base = part
        if base == "*":
            lo_v, hi_v = lo, hi
        elif "-" in base:
            a, b = base.split("-", 1)
            lo_v, hi_v = int(a), int(b)
        else:
            lo_v = hi_v = int(base)
        if lo_v <= value <= hi_v and (value - lo_v) % step == 0:
            return True
    return False

def cron_next(expr, from_dt):
    ok, _ = cron_validate(expr)
    if not ok:
        return None
    fields = expr.split()
    t = from_dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
    for _ in range(60 * 24 * 7):
        dow = t.weekday()  # Mon=0..Sun=6; cron Sun=0/7
        cron_dow = (dow + 1) % 7
        if (_cron_match(fields[0], t.minute, 0, 59) and
                _cron_match(fields[1], t.hour, 0, 23) and
                _cron_match(fields[2], t.day, 1, 31) and
                _cron_match(fields[3], t.month, 1, 12) and
                (_cron_match(fields[4], cron_dow, 0, 7) or
                 _cron_match(fields[4], 7 if cron_dow == 0 else cron_dow, 0, 7))):
            return t
        t += timedelta(minutes=1)
    return None

def cron_thread():
    while True:
        try:
            time.sleep(30)
            cfg = load_config()
            if not cfg.get("cron_enabled") or not (cfg.get("cron_expr") or "").strip():
                with _run_lock:
                    run_state["next_run"] = None
                continue
            nxt = cron_next(cfg["cron_expr"], datetime.now())
            with _run_lock:
                run_state["next_run"] = nxt.strftime("%Y-%m-%d %H:%M") if nxt else None
            if nxt is None:
                continue
            now = datetime.now()
            if now >= nxt - timedelta(seconds=30) and now < nxt + timedelta(seconds=30):
                minute_key = now.strftime("%Y-%m-%d %H:%M")
                if cron_state.get("last_fire_minute") != minute_key:
                    cron_state["last_fire_minute"] = minute_key
                    if start_run():
                        log_msg(f"CRON 定时触发运行 {cfg['cron_expr']}")
        except Exception as e:
            print(f"cron thread error: {e}", flush=True)

# ---------------- IP source parsing ----------------
IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
IPV6_BRACKET_RE = re.compile(r"\[([0-9a-fA-F:]+)\]")
IPV6_RE = re.compile(r"\b(?:[0-9a-fA-F]{0,4}:){2,7}[0-9a-fA-F]{0,4}\b")

def _carrier_of(line):
    for label, code in CARRIER_MAP.items():
        if label in line:
            return code
    return None

def parse_source_text(text):
    """Return (v4 dict carrier->[ip], v6 dict carrier->[ip]) in source order.
    IPv6 lines without a carrier label default to Unicom (cucc)."""
    v4 = {c: [] for c in CARRIERS}
    v6 = {c: [] for c in CARRIERS}
    seen4 = {c: set() for c in CARRIERS}
    seen6 = {c: set() for c in CARRIERS}
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        m6b = IPV6_BRACKET_RE.search(line)
        if m6b:
            cand = m6b.group(1)
            try:
                import ipaddress
                if not isinstance(ipaddress.ip_address(cand), type(ipaddress.IPv6Address("::1"))):
                    continue
            except Exception:
                continue
            carrier = _carrier_of(line) or "cucc"  # no carrier label -> Unicom
            if cand not in seen6[carrier]:
                seen6[carrier].add(cand)
                v6[carrier].append(cand)
            continue
        m4 = IPV4_RE.search(line)
        if m4:
            ip = m4.group(0)
            # skip header/footer lines (no carrier, no latency) e.g. 162.159.198.1 / 162.159.197.1
            carrier = _carrier_of(line)
            if carrier is None:
                if "|" in line and ("ms" in line or "MB/s" in line or "mb/s" in line.lower()):
                    carrier = "bgp"
                elif "|" not in line:
                    carrier = "bgp"
                else:
                    continue
            if ip not in seen4[carrier]:
                seen4[carrier].add(ip)
                v4[carrier].append(ip)
            continue
        m6 = IPV6_RE.search(line)
        if m6 and ":" in m6.group(0):
            cand = m6.group(0)
            # bare (non-bracket) IPv6: validate it; if invalid, try
            # removing a folded-in ":<port>" (e.g. bare "2606:...:443#..."
            # lines) and a trailing ":" left by the regex, then re-validate.
            # Invalid candidates are dropped, never counted or tested.
            try:
                import ipaddress
                _v6type = type(ipaddress.IPv6Address("::1"))

                def _is_v6(s):
                    try:
                        return isinstance(ipaddress.ip_address(s), _v6type)
                    except Exception:
                        return False

                if not _is_v6(cand):
                    fixed = re.sub(r":\d{1,5}$", "", cand.rstrip(":"))
                    if fixed == cand or not _is_v6(fixed):
                        continue
                    cand = fixed
            except Exception:
                continue
            carrier = _carrier_of(line) or "cucc"
            if cand not in seen6[carrier]:
                seen6[carrier].add(cand)
                v6[carrier].append(cand)
    return v4, v6

def _fetch_url_text(url, attempts=3, timeout=15):
    """Fetch one source URL with retries on transient errors (stdlib only).

    The R4S -> bestcf.pages.dev path intermittently stalls mid-TLS-handshake
    or mid-read (measured 2026-12-12: 5 of 12 single urlopen attempts timed
    out at 30s, while the same URL succeeded 1-13s later on a fresh
    connection). Retry transient network errors only; HTTP status errors
    (e.g. 404) are raised at once and never retried. Returns decoded text.
    """
    last_err = None
    for attempt in range(1, attempts + 1):
        try:
            req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", errors="ignore")
        except HTTPError:
            raise
        except Exception as e:
            last_err = e
            if attempt < attempts:
                wait = 2 if attempt == 1 else 5
                log_msg(f"IP源拉取重试 {url}: 第{attempt}次失败 {e}, {wait}s后重试")
                time.sleep(wait)
    raise last_err


def fetch_sources(cfg):
    merged4 = {c: [] for c in CARRIERS}
    merged6 = {c: [] for c in CARRIERS}
    seen4 = {c: set() for c in CARRIERS}
    seen6 = {c: set() for c in CARRIERS}
    errors = []
    per_source = []
    for url in cfg.get("sources", []):
        url = url.strip()
        # "#" or "//" prefix = comment line, do not fetch this source
        if not url or url.startswith("#") or url.startswith("//"):
            continue
        try:
            text = _fetch_url_text(url)
            parsed4, parsed6 = parse_source_text(text)
            counts4 = {}
            counts6 = {}
            for car in CARRIERS:
                new = [ip for ip in parsed4[car] if ip not in seen4[car]]
                for ip in new:
                    seen4[car].add(ip)
                merged4[car].extend(new)
                counts4[car] = len(parsed4[car])
                new6 = [ip for ip in parsed6[car] if ip not in seen6[car]]
                for ip in new6:
                    seen6[car].add(ip)
                merged6[car].extend(new6)
                counts6[car] = len(parsed6[car])
            per_source.append({"url": url, "counts": counts4, "counts6": counts6,
                               "ipv4": sum(counts4.values()), "ipv6": sum(counts6.values()),
                               "first4": {c: (parsed4[c][0] if parsed4[c] else None) for c in CARRIERS},
                               "first6": {c: (parsed6[c][0] if parsed6[c] else None) for c in CARRIERS},
                               "lines": len(text.splitlines())})
            log_msg(f"IP源拉取成功 {url} IPV4 电信{counts4['ctcc']} 联通{counts4['cucc']} 移动{counts4['cmcc']} 多线{counts4['bgp']} | IPV6 电信{counts6['ctcc']} 联通{counts6['cucc']} 移动{counts6['cmcc']} 多线{counts6['bgp']}")
        except Exception as e:
            errors.append(f"{url}: {e}")
            log_msg(f"IP源拉取失败 {url}: {e}")
    total4 = {k: len(v) for k, v in merged4.items()}
    total6 = {k: len(v) for k, v in merged6.items()}
    return {"merged": merged4, "merged6": merged6,
            "ipv6": [ip for c in CARRIERS for ip in merged6[c]],
            "total": total4, "total6": total6, "errors": errors, "per_source": per_source}

def _doh_one(url, headers):
    """One DoH JSON query; returns [ipv4] or []."""
    try:
        req = Request(url, headers=dict(headers, **{"User-Agent": "Mozilla/5.0"}))
        with urlopen(req, timeout=5) as r:
            body = json.loads(r.read().decode("utf-8", "ignore") or "{}")
        ips = []
        for ans in body.get("Answer", []) or []:
            if ans.get("type") == 1:
                m = IPV4_RE.search(str(ans.get("data", "")))
                if m:
                    ips.append(m.group(0))
        return ips
    except Exception:
        return []

def _getaddrinfo_a(fqdn):
    """System resolver view (fast locally); returns [ipv4] or []."""
    try:
        infos = socket.getaddrinfo(fqdn, 443, socket.AF_INET, socket.SOCK_STREAM)
        return sorted({info[4][0] for info in infos})
    except Exception:
        return []

def _a_records(fqdn):
    """A records for fqdn from several views in PARALLEL, each capped at
    ~8s by result timeout (a blackholed DoH request on this network once
    hung ~50s despite urlopen(timeout=10), so sequential calls are not
    safe here): Cloudflare DoH, Google DoH, and the local system resolver.
    The views are complementary — the local resolver sees the line
    matching the home ISP, a public resolver sees the default line — so
    all results are merged and deduplicated. Never raises; [] on failure.
    Stuck workers are abandoned via shutdown(wait=False); the executor
    threads are daemons and never block the run."""
    jobs = [
        ("https://cloudflare-dns.com/dns-query?name=%s&type=A" % quote(fqdn, safe=""),
         {"Accept": "application/dns-json"}),
        ("https://dns.google/resolve?name=%s&type=A" % quote(fqdn, safe=""),
         {"Accept": "application/json"}),
    ]
    out = []
    ex = ThreadPoolExecutor(max_workers=3)
    try:
        futs = [ex.submit(_doh_one, url, h) for url, h in jobs]
        futs.append(ex.submit(_getaddrinfo_a, fqdn))
        for fut in futs:
            try:
                for ip in fut.result(timeout=8) or []:
                    # Drop non-public addresses: some resolvers answer with
                    # fake/proxy IPs (e.g. 198.18.0.0/15 benchmarking range)
                    # for these hostnames — they are unroutable and must
                    # never enter the test pool.
                    try:
                        import ipaddress
                        if not ipaddress.ip_address(ip).is_global:
                            continue
                    except Exception:
                        continue
                    if ip not in out:
                        out.append(ip)
            except Exception:
                continue
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return out

def fetch_existing_dns_ips(cfg, merged):
    """Fetch A records of yx/cu/ct/cm.<domain> (the IPs currently deployed
    by DDNS) and add the ones not already in the source lists to the
    Unicom test pool (merged['cucc']). Returns (new_ips, dup_ips).
    Never raises: on any failure logs a warning and returns ([], [])."""
    domain = (cfg.get("domain") or "").strip().rstrip(".")
    px = cfg.get("prefixes", {})
    if not domain:
        return [], []
    new_ips, dup_ips = [], []
    counts = {}
    all_dns = set()  # unique IPs fetched from DNS across all hostnames
    try:
        # All A records of the public domain as ONE pool (no carrier split):
        # yx/cu/ct/cm.<domain> plus the bare <domain> itself.
        targets = [("yx", f"{px.get('yx', 'yx')}.{domain}"),
                   ("cu", f"{px.get('cu', 'cu')}.{domain}"),
                   ("ct", f"{px.get('ct', 'ct')}.{domain}"),
                   ("cm", f"{px.get('cm', 'cm')}.{domain}"),
                   ("bare", domain)]
        ex = ThreadPoolExecutor(max_workers=5)
        try:
            futs = {ex.submit(_a_records, fqdn): (key, fqdn) for key, fqdn in targets}
            for fut in as_completed(futs):
                key, fqdn = futs[fut]
                try:
                    ips = fut.result(timeout=15)
                except Exception as e:
                    log_msg(f"警告: 查询现有 DNS {fqdn} A 记录失败: {e}")
                    counts[key] = 0
                    continue
                counts[key] = len(ips)
                if not ips:
                    log_msg(f"警告: {fqdn} 无 A 记录, 跳过")
                    continue
                for ip in ips:
                    if ip in all_dns:
                        continue  # same IP under another hostname (e.g. bare CNAME -> yx)
                    all_dns.add(ip)
                    if ip in merged.get("cucc", []):
                        if ip not in dup_ips:
                            dup_ips.append(ip)
                    else:
                        new_ips.append(ip)
                        merged.setdefault("cucc", []).append(ip)
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
    except Exception as e:
        log_msg(f"警告: 获取现有 DDNS IP 失败: {e}")
        return new_ips, dup_ips
    merged_total = len(all_dns)
    log_msg(f"EXISTING DNS A: yx={counts.get('yx', 0)} cu={counts.get('cu', 0)} "
            f"ct={counts.get('ct', 0)} cm={counts.get('cm', 0)} bare={counts.get('bare', 0)}, "
            f"MERGED TOTAL={merged_total}, NEW={len(new_ips)} "
            f"{','.join(new_ips) if new_ips else '—'} | 已在源中{len(dup_ips)}个 "
            f"{','.join(dup_ips) if dup_ips else '—'} (按联通候选参与本地测速)")
    return new_ips, dup_ips

# ---------------- TCPing + speed test ----------------
# ICMP ping is NOT used anywhere: latency is measured with TCP connect
# (socket.create_connection to ip:port), which works without ICMP.
# Downloads use stdlib http.client over TLS with SNI = test host
# (no curl subprocess either).

def tcping(ip, port, timeout=3.0):
    """One TCP connect; returns connect time in ms, or None on failure."""
    t0 = time.monotonic()
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return (time.monotonic() - t0) * 1000.0
    except Exception:
        return None

def tcping_one(ip, version, cfg):
    """Stage 1: TCPing only, no download. Returns avg latency + loss."""
    port = int(cfg.get("port", 443))
    rounds = int(cfg.get("rounds", 2))
    lats, fails = [], 0
    per_round = []
    for _ in range(rounds):
        if stop_event.is_set():
            break
        ms = tcping(ip, port, timeout=3.0)
        per_round.append(round(ms, 2) if ms is not None else None)
        if ms is None:
            fails += 1
        else:
            lats.append(ms)
    avg_lat = sum(lats) / len(lats) if lats else None
    loss_rate = (fails / rounds) if rounds else 1.0
    return {"ip": ip, "version": version, "carrier": "cucc",
            "latency_ms": round(avg_lat, 2) if avg_lat is not None else None,
            "loss_rate": loss_rate, "loss_pct": round(loss_rate * 100.0, 2),
            "rounds_ok": len(lats), "rounds_total": rounds,
            "rounds": per_round}

class _SNIConn(http.client.HTTPSConnection):
    """HTTPS to a literal IP with SNI/Host set to the test host."""
    def __init__(self, ip, sni, timeout=30):
        self._ctx = ssl.create_default_context()
        super().__init__(ip, 443, timeout=timeout, context=self._ctx)
        self._ip, self._sni = ip, sni
    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._ctx.wrap_socket(self.sock, server_hostname=self._sni)

def _download_round(ip, cfg):
    """One HTTPS download round via SNI connection.
    Returns (sustained_speed_bps, time_total, mode) where mode is
    'sustained' (measured on bytes received after first_byte + slowstart
    seconds, i.e. past the TCP slow-start ramp) or 'fallback' (the body
    transfer was shorter than the slow-start window, so the overall body
    average is used instead — TLS handshake time is still excluded).
    Returns None on failure."""
    host = cfg.get("test_host", "speed.cloudflare.com")
    dl_bytes = int(cfg.get("download_size_mb", 10)) * 1000000
    slowstart = float(cfg.get("slowstart_secs", 5))
    try:
        c = _SNIConn(ip, host, timeout=60)
        t0 = time.monotonic()
        c.request("GET", f"/__down?bytes={dl_bytes}",
                  headers={"Host": host, "User-Agent": "Mozilla/5.0", "Connection": "close"})
        r = c.getresponse()
        if r.status != 200:
            c.close()
            return None
        timeline = []  # (elapsed_since_request, total_body_bytes)
        total = 0
        t_first = None
        while True:
            chunk = r.read(65536)
            if not chunk:
                break
            total += len(chunk)
            now = time.monotonic() - t0
            if t_first is None:
                t_first = now
            timeline.append((now, total))
        c.close()
        if not timeline or total <= 0 or t_first is None:
            return None
        t_end = timeline[-1][0]
        body_time = t_end - t_first
        ss_mark = t_first + slowstart
        if t_end > ss_mark and body_time > slowstart:
            bytes_at_ss = 0
            for t, b in timeline:
                if t <= ss_mark:
                    bytes_at_ss = b
                else:
                    break
            sust_bytes = total - bytes_at_ss
            sust_time = t_end - ss_mark
            if sust_bytes > 0 and sust_time > 0:
                return (sust_bytes / sust_time, t_end, "sustained")
        if body_time > 0:
            return (total / body_time, t_end, "fallback")
        return None
    except Exception:
        return None

def compute_score(speed_bps, latency_ms, loss_rate):
    """Weighted score: (speed_mbps*0.7 + (300-min(latency,300))*0.3)
    * max(0, 1-loss_rate*2). loss_rate is a fraction 0..1."""
    speed_mbps = (speed_bps or 0.0) * 8.0 / 1e6
    lat = latency_ms if latency_ms is not None else 300.0
    penalty = max(0.0, 1.0 - (loss_rate or 0.0) * 2.0)
    return (speed_mbps * 0.7 + (300.0 - min(lat, 300.0)) * 0.3) * penalty

def speedtest_one(ip, version, stage1, cfg):
    """Stage 2: ROUNDS download rounds for one survivor.
    Returns a result dict (score in 'score') or None on fatal error."""
    rounds = int(cfg.get("rounds", 2))
    speeds, modes = [], []
    ok = 0
    for _ in range(rounds):
        if stop_event.is_set():
            break
        res = _download_round(ip, cfg)
        if res is not None:
            sp, _tt, mode = res
            if sp > 0:
                speeds.append(sp)
                modes.append(mode)
                ok += 1
    if not speeds:
        return {"ip": ip, "version": version, "carrier": "cucc",
                "latency_ms": stage1["latency_ms"], "loss_rate": stage1["loss_rate"],
                "loss_pct": stage1["loss_pct"], "speed_bps": 0.0,
                "rounds_ok": 0, "rounds_total": rounds, "score": 0.0,
                "mode": "failed"}
    avg_sp = sum(speeds) / len(speeds)
    raw = compute_score(avg_sp, stage1["latency_ms"], stage1["loss_rate"])
    return {"ip": ip, "version": version, "carrier": "cucc",
            "latency_ms": stage1["latency_ms"], "loss_rate": stage1["loss_rate"],
            "loss_pct": stage1["loss_pct"], "speed_bps": avg_sp,
            "rounds_ok": ok, "rounds_total": rounds, "score": raw,
            "mode": modes[-1] if modes else "fallback"}

# ---------------- Huawei Cloud DNS ----------------
def _sha256_hex(s):
    return hashlib.sha256(s.encode()).hexdigest()

def hw_request(cfg, method, path, query, body):
    ak = cfg.get("hw_ak", "")
    sk = cfg.get("hw_sk", "")
    date = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    body_str = json.dumps(body, separators=(",", ":"), ensure_ascii=False) if body is not None else ""
    payload_hash = _sha256_hex(body_str)
    canonical_uri = path.rstrip("/") + "/"
    canonical_headers = f"content-type:application/json\nhost:{HW_HOST}\nx-sdk-date:{date}\n"
    signed_headers = "content-type;host;x-sdk-date"
    canonical_request = (method + "\n" + canonical_uri + "\n" + query + "\n" +
                         canonical_headers + "\n" + signed_headers + "\n" + payload_hash)
    req_hash = _sha256_hex(canonical_request)
    string_to_sign = f"SDK-HMAC-SHA256\n{date}\n{req_hash}"
    sig = hmac.new(sk.encode(), string_to_sign.encode(), hashlib.sha256).hexdigest()
    auth = f"SDK-HMAC-SHA256 Access={ak}, SignedHeaders={signed_headers}, Signature={sig}"
    url = HW_ENDPOINT + path + ("?" + query if query else "")
    headers = {"Content-Type": "application/json", "Host": HW_HOST,
               "X-Sdk-Date": date, "Authorization": auth}
    data = body_str.encode() if body is not None else None
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except Exception:
            return e.code, {}
    except Exception as e:
        return 0, {"error": str(e)}

def hw_find_zone(cfg):
    domain = cfg["domain"].strip().rstrip(".")
    q = urlencode([("name", domain + "."), ("search_mode", "equal"), ("type", "public")])
    status, body = hw_request(cfg, "GET", "/v2/zones", q, None)
    if status not in (200, 201):
        return None, f"查询域名失败 HTTP={status} {body.get('error_msg') or body.get('message') or ''}"
    zones = body.get("zones", [])
    if not zones:
        return None, "域名不存在"
    z = zones[0]
    if z.get("name") != domain + ".":
        return None, f"域名不匹配: {z.get('name')}"
    return z.get("id"), ""

def hw_upsert(cfg, zone_id, label, name, rtype, line, ips):
    ttl = int(cfg.get("ttl", 300))
    q = urlencode([("line_id", line), ("name", name), ("search_mode", "equal"), ("type", rtype)])
    status, body = hw_request(cfg, "GET", f"/v2.1/zones/{zone_id}/recordsets", q, None)
    if status not in (200, 201):
        return {"name": name, "type": rtype, "line": line, "ips": ips, "status": "fail",
                "verified": False, "record_id": "", "message": f"查询失败 HTTP={status}"}
    rec_id = ""
    rsets = body.get("recordsets", [])
    if rsets:
        r0 = rsets[0]
        found_line = r0.get("line") or "default_view"
        if r0.get("name") == name and r0.get("type") == rtype and found_line == line:
            rec_id = r0.get("id", "")
    if rec_id:
        b = {"name": name, "type": rtype, "ttl": ttl, "records": ips}
        status2, body2 = hw_request(cfg, "PUT", f"/v2.1/zones/{zone_id}/recordsets/{rec_id}", "", b)
        action = "更新"
    else:
        b = {"name": name, "type": rtype, "ttl": ttl, "records": ips, "line": line, "weight": 1}
        status2, body2 = hw_request(cfg, "POST", f"/v2.1/zones/{zone_id}/recordsets", "", b)
        action = "创建"
        if isinstance(body2, dict):
            rec_id = body2.get("id", rec_id)
    if status2 not in (200, 201, 202):
        msg = body2.get("error_msg") or body2.get("message") or str(body2)[:200]
        return {"name": name, "type": rtype, "line": line, "ips": ips, "status": "fail",
                "verified": False, "record_id": rec_id, "message": f"{action}失败 HTTP={status2} {msg}"}
    status3, body3 = hw_request(cfg, "GET", f"/v2.1/zones/{zone_id}/recordsets", q, None)
    verified = False
    if status3 in (200, 201) and body3.get("recordsets"):
        r0 = body3["recordsets"][0]
        actual = r0.get("records", [])
        verified = (set(actual) == set(ips) and int(r0.get("ttl", 0)) == ttl)
        if not rec_id:
            rec_id = r0.get("id", "")
    return {"name": name, "type": rtype, "line": line, "ips": ips,
            "status": "ok" if verified else "fail",
            "verified": verified, "record_id": rec_id,
            "message": f"{action}成功, 回读{'通过' if verified else '不匹配'}"}

def do_ddns(cfg, selections):
    """selections: unicom/telecom/mobile/bgp/ipv6 lists.
    yx default_view A = UNION of ct+cu+cm (deduplicated)."""
    domain = cfg["domain"].strip().rstrip(".")
    px = cfg.get("prefixes", {})
    def fqdn(p): return f"{p}.{domain}."
    zone_id, err = hw_find_zone(cfg)
    if not zone_id:
        log_msg(f"DDNS失败: {err}")
        return [], False
    log_msg(f"DDNS域名 {domain}. zone_id已定位")
    # selections arrive final: unicom is already top-N by score; telecom /
    # mobile / bgp / ipv6 are per-source lists (variable length, NOT limited
    # by preferred_count). Do not slice them back down to N.
    n = int(cfg.get("preferred_count", 3))
    unicom = selections.get("unicom", [])[:n]
    telecom = list(selections.get("telecom", []))
    mobile = list(selections.get("mobile", []))
    bgp = list(selections.get("bgp", []))
    ipv6 = list(selections.get("ipv6", []))
    # yx = union of all carrier IPs being DDNS'd (ct + cu + cm, dedup, order unicom/telecom/mobile)
    yx_union = []
    for ip in unicom + telecom + mobile:
        if ip not in yx_union:
            yx_union.append(ip)
    if not yx_union:
        yx_union = bgp
    log_msg(f"YX 联合 IP 共 {len(yx_union)} 个 = 联通{len(unicom)} + 电信{len(telecom)} + 移动{len(mobile)}")
    jobs = []
    if yx_union:
        jobs.append(("YX 默认 IPV4", fqdn(px.get("yx", "yx")), "A", "default_view", yx_union))
    if ipv6:
        jobs.append(("YX 默认 IPV6", fqdn(px.get("yx", "yx")), "AAAA", "default_view", ipv6))
    if unicom:
        jobs.append(("YX 联通 IPV4", fqdn(px.get("yx", "yx")), "A", "Liantong", unicom))
    if telecom:
        jobs.append(("YX 电信 IPV4", fqdn(px.get("yx", "yx")), "A", "Dianxin", telecom))
    if mobile:
        jobs.append(("YX 移动 IPV4", fqdn(px.get("yx", "yx")), "A", "Yidong", mobile))
    if ipv6:
        jobs.append(("IPV6 默认 IPV6", fqdn(px.get("ipv6", "ipv6")), "AAAA", "default_view", ipv6))
    if unicom:
        jobs.append(("CU 默认 IPV4", fqdn(px.get("cu", "cu")), "A", "default_view", unicom))
    if telecom:
        jobs.append(("CT 默认 IPV4", fqdn(px.get("ct", "ct")), "A", "default_view", telecom))
    if mobile:
        jobs.append(("CM 默认 IPV4", fqdn(px.get("cm", "cm")), "A", "default_view", mobile))
    results = []
    overall = True
    for label, name, rtype, line, ips in jobs:
        log_msg(f"DDNS {label} {name} {rtype} {line} -> {','.join(ips)}")
        rec = hw_upsert(cfg, zone_id, label, name, rtype, line, ips)
        rec["label"] = label
        results.append(rec)
        log_msg(f"DDNS {label}: {rec['status']} {rec['message']}")
        if rec["status"] != "ok":
            overall = False
    if not ipv6:
        log_msg("DDNS跳过 IPV6 记录: 无可用 IPV6 候选")
    return results, overall

# ---------------- Bark ----------------
def send_bark(cfg, ddns_ok, sections, run_time_str):
    token = cfg.get("bark_token", "")
    if not token:
        log_msg("Bark推送跳过: 未配置 Token")
        return "skipped: no token"
    lines = [f"DDNS结果：{'Success' if ddns_ok else 'Failure'}"]
    for title, domain, ips in sections:
        lines.append(f"[{title} {domain}]")
        lines.extend(ips)
    body = "\n".join(lines)
    title = f"Cloudflare优选{run_time_str}"
    url = ("https://api.day.app/" + quote(token, safe="") + "/" +
           quote(title, safe="") + "/" + quote(body, safe="") + "?group=R4S%20DDNS")
    try:
        req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode() or "{}")
            code = data.get("code")
            log_msg(f"Bark推送 HTTP={r.status} code={code}")
            return f"HTTP {r.status} code={code}"
    except HTTPError as e:
        log_msg(f"Bark推送失败 HTTP={e.code}")
        return f"HTTP {e.code}"
    except Exception as e:
        log_msg(f"Bark推送失败 {e}")
        return f"error {e}"

# ---------------- run orchestration ----------------
def run_full():
    started = datetime.now()
    started_str = started.strftime("%Y-%m-%d %H:%M:%S")
    stop_event.clear()
    db_clear_results()
    with _run_lock:
        run_state.update({"status": "running", "phase": "FETCH", "progress": 5,
                          "started_at": started_str, "logs": [], "summary": None,
                          "tcping_top": None})
    rid = db_insert_run(started_str)
    with _run_lock:
        run_state["run_id"] = rid
    cfg = load_config()
    selections = {"unicom": [], "telecom": [], "mobile": [], "bgp": [], "ipv6": []}
    ddns_results, ddns_ok, bark_status = [], False, ""
    error = ""
    candidates_n, tested_n = 0, 0
    stopped = False
    try:
        log_msg("开始: 拉取 IP 源")
        fetched = fetch_sources(cfg)
        merged = fetched["merged"]
        merged6 = fetched["merged6"]
        ipv6_all = fetched["ipv6"]
        candidates_n = sum(fetched["total"].values()) + sum(fetched["total6"].values())
        log_msg(f"IP源合计 IPV4 电信{len(merged['ctcc'])} 联通{len(merged['cucc'])} 移动{len(merged['cmcc'])} 多线{len(merged['bgp'])} | IPV6 电信{len(merged6['ctcc'])} 联通{len(merged6['cucc'])} 移动{len(merged6['cmcc'])} 多线{len(merged6['bgp'])}")
        with _run_lock:
            run_state.update({"source_total": fetched["total"], "source_total6": fetched["total6"]})
        # Item 7: existing DDNS IPs (yx/cu/ct/cm.<domain> A records) join the
        # Unicom test pool so the currently deployed IPs are re-tested too.
        existing_new, existing_dup = fetch_existing_dns_ips(cfg, merged)
        candidates_n += len(existing_new)
        existing_info = {"added": existing_new, "already": existing_dup}
        if stop_event.is_set():
            raise _Stopped()
        n = int(cfg.get("preferred_count", 3))
        rounds = int(cfg.get("rounds", 2))
        elim_loss = float(cfg.get("elim_loss_pct", 5))
        elim_lat = float(cfg.get("elim_latency_ms", 300))
        st_count = int(cfg.get("speedtest_count", 10))
        # --- Item 5: non-Unicom = per-source FIRST IP, NOT limited by COUNT ---
        def _per_source_first(key, carrier):
            out = []
            for s in fetched["per_source"]:
                ip = (s.get(key) or {}).get(carrier)
                if ip and ip not in out:
                    out.append(ip)
            return out
        selections["telecom"] = _per_source_first("first4", "ctcc")
        selections["mobile"] = _per_source_first("first4", "cmcc")
        selections["bgp"] = _per_source_first("first4", "bgp")
        telecom6 = _per_source_first("first6", "ctcc")
        mobile6 = _per_source_first("first6", "cmcc")
        log_msg(f"非联通按源取首: 电信{len(selections['telecom'])}个 {','.join(selections['telecom'])} | 移动{len(selections['mobile'])}个 {','.join(selections['mobile'])} | 多线{len(selections['bgp'])}个")
        # --- Stage 1: TCPing screening (no download) ---
        with _run_lock:
            run_state.update({"phase": "TCPING", "progress": 20})
        test_targets = []
        if cfg.get("ipv4_enabled", True):
            for ip in merged["cucc"]:
                test_targets.append((ip, 4))
        if cfg.get("ipv6_enabled", True):
            for ip in merged6["cucc"]:
                test_targets.append((ip, 6))
        stage1 = {}  # (ip, ver) -> tcping result
        stage_stats = {"tested": 0, "survivors": 0, "elim_loss": 0, "elim_latency": 0,
                       "stage2_tested": 0}
        tcp_top = []
        if test_targets:
            log_msg(f"第一阶段 TCPING 海选 UNICOM 候选 {len(test_targets)} 个, {rounds}轮, 淘汰: 丢包>{elim_loss:.0f}% 或 延迟>{elim_lat:.0f}ms, 并发{cfg.get('concurrency', 20)}")
            conc = max(1, int(cfg.get("concurrency", 20)))
            with ThreadPoolExecutor(max_workers=conc) as ex:
                futs = {ex.submit(tcping_one, ip, ver, cfg): (ip, ver) for ip, ver in test_targets}
                done = 0
                for fut in as_completed(futs):
                    done += 1
                    if stop_event.is_set():
                        for f in futs:
                            f.cancel()
                        raise _Stopped()
                    try:
                        r = fut.result()
                    except Exception:
                        ip, ver = futs[fut]
                        r = {"ip": ip, "version": ver, "carrier": "cucc", "latency_ms": None,
                             "loss_rate": 1.0, "loss_pct": 100.0, "rounds_ok": 0, "rounds_total": rounds,
                             "rounds": [None] * rounds}
                    stage1[(r["ip"], r["version"])] = r
                    with _run_lock:
                        run_state["progress"] = 20 + int(25 * done / max(1, len(test_targets)))
            stage_stats["tested"] = len(stage1)
            # eliminate by loss / latency
            survivors4, survivors6 = [], []
            for (ip, ver), r in stage1.items():
                lat = r["latency_ms"]
                loss_ok = r["loss_rate"] * 100.0 <= elim_loss
                lat_ok = lat is not None and lat <= elim_lat
                if not loss_ok:
                    stage_stats["elim_loss"] += 1
                    log_msg(f"ELIMINATE {ip} LOSS {r['loss_pct']:.2f}% > {elim_loss:.0f}%")
                elif not lat_ok:
                    stage_stats["elim_latency"] += 1
                    lat_s = f"{lat:.2f}ms" if lat is not None else "TIMEOUT"
                    log_msg(f"ELIMINATE {ip} LATENCY {lat_s} > {elim_lat:.0f}ms")
                else:
                    (survivors4 if ver == 4 else survivors6).append(r)
            survivors4.sort(key=lambda r: r["latency_ms"] if r["latency_ms"] is not None else 9999)
            survivors6.sort(key=lambda r: r["latency_ms"] if r["latency_ms"] is not None else 9999)
            stage_stats["survivors"] = len(survivors4) + len(survivors6)
            log_msg(f"第一阶段完成: 测试{len(stage1)}个, 淘汰丢包{stage_stats['elim_loss']}个, 淘汰延迟{stage_stats['elim_latency']}个, 剩余{stage_stats['survivors']}个")
            # TCPing TOP IPV4 # 10: IPv4 survivors only, by avg latency asc, top 10
            _v4_surv = sorted(survivors4,
                              key=lambda r: r["latency_ms"] if r["latency_ms"] is not None else 9999)
            tcp_top = [{"ip": r["ip"], "version": r["version"],
                        "rounds": r.get("rounds") or [],
                        "avg": r["latency_ms"]} for r in _v4_surv[:10] if ":" not in r["ip"]]
            with _run_lock:
                run_state["tcping_top"] = tcp_top
            # --- Stage 2: real download test, top speedtest_count per version ---
            stage2_targets = survivors4[:st_count] + survivors6[:st_count]
            tested_n = len(stage1)
            if stage2_targets:
                with _run_lock:
                    run_state.update({"phase": "SPEEDTEST", "progress": 50})
                log_msg(f"第二阶段测速: 前{st_count}个低延迟 IP (IPV4 {min(len(survivors4), st_count)}个 + IPV6 {min(len(survivors6), st_count)}个), {cfg.get('download_size_mb', 10)}MB x {rounds}轮, 慢启{cfg.get('slowstart_secs', 5)}s")
                stage2 = []
                with ThreadPoolExecutor(max_workers=conc) as ex:
                    futs = {ex.submit(speedtest_one, r["ip"], r["version"], r, cfg): (r["ip"], r["version"]) for r in stage2_targets}
                    done = 0
                    for fut in as_completed(futs):
                        done += 1
                        if stop_event.is_set():
                            for f in futs:
                                f.cancel()
                            raise _Stopped()
                        try:
                            r = fut.result()
                        except Exception:
                            r = None
                        if r is None:
                            continue
                        stage2.append(r)
                        with _run_lock:
                            run_state["progress"] = 50 + int(20 * done / max(1, len(stage2_targets)))
                stage_stats["stage2_tested"] = len(stage2)
                # No location-based filtering: every Stage 2 result is kept and the
                # score is the raw weighted score (no location factor).
                kept = list(stage2)
                for r in kept:
                    r["raw_score"] = round(r["score"], 2)
                    r["score"] = round(r["score"], 2)
                v4 = [r for r in kept if r["version"] == 4 and r["rounds_ok"] > 0]
                v6 = [r for r in kept if r["version"] == 6 and r["rounds_ok"] > 0]
                v4.sort(key=lambda r: -r["score"])
                v6.sort(key=lambda r: -r["score"])
                selections["unicom"] = [r["ip"] for r in v4[:n]]
                v6_top = [r["ip"] for r in v6[:n]]
                # IPv6 list = Unicom v6 tested top-N + Telecom/Mobile v6 per-source first
                ipv6_list = []
                for ip in v6_top + telecom6 + mobile6:
                    if ip not in ipv6_list:
                        ipv6_list.append(ip)
                selections["ipv6"] = ipv6_list
                for r in v4[:n] + v6[:n]:
                    lat = f"{r['latency_ms']:.2f}" if r["latency_ms"] is not None else "-"
                    log_msg(f"UNICOM 优选 {r['ip']} 延迟{lat}ms 速度{r['speed_bps']/1000000:.2f}MB/s 丢包{r['loss_pct']:.2f}% 评分{r['score']:.2f} [{r.get('mode', '')}]")
                for r in kept:
                    db_insert_result(rid, r)
                if not v4 and not v6:
                    log_msg("警告: 第二阶段测速无成功结果, 将用多线前 N 个做 YX 默认回退")
            else:
                tested_n = len(stage1)
                log_msg("警告: 第一阶段无幸存者, 跳过第二阶段测速")
                selections["unicom"] = []
                ipv6_list = []
                for ip in telecom6 + mobile6:
                    if ip not in ipv6_list:
                        ipv6_list.append(ip)
                selections["ipv6"] = ipv6_list
        else:
            tested_n = 0
            log_msg("警告: 无 UNICOM 候选可测")
            selections["ipv6"] = []
            for ip in telecom6 + mobile6:
                if ip not in selections["ipv6"]:
                    selections["ipv6"].append(ip)
        if stop_event.is_set():
            raise _Stopped()
        # GUARD: no IP data to submit -> skip DDNS and Bark entirely.
        # Submission set = yx union (unicom+telecom+mobile, bgp fallback) + ipv6.
        # Partial data (some carriers empty) is NOT "no data" — only an
        # entirely empty set triggers the skip.
        _yx_guard = []
        for _ip in selections["unicom"] + selections["telecom"] + selections["mobile"]:
            if _ip not in _yx_guard:
                _yx_guard.append(_ip)
        if not _yx_guard:
            _yx_guard = list(selections["bgp"])
        if not _yx_guard and not selections["ipv6"]:
            log_msg("NO IP DATA - SKIP DDNS AND BARK 无 IP 数据，跳过 DDNS 与推送")
            _dur = (datetime.now() - started).total_seconds()
            _summary = {"unicom": selections["unicom"], "telecom": selections["telecom"],
                        "mobile": selections["mobile"], "bgp": selections["bgp"],
                        "ipv6": selections["ipv6"], "yx_union": [],
                        "ddns": [], "source_total": fetched["total"],
                        "source_total6": fetched["total6"], "tcping_top": tcp_top,
                        "existing_dns": existing_info}
            with _run_lock:
                run_state.update({"status": "FAILED", "phase": "DONE",
                                  "progress": 100, "summary": _summary})
            db_finish_run(rid, datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                          "failed", _dur, candidates_n, tested_n,
                          _summary, "NoData", "skipped: no data",
                          "no IP data to submit - skipped DDNS and Bark")
            log_msg(f"完成 用时{_dur:.1f}s 无 IP 数据 DDNS=Skipped Bark=Skipped")
            return
        with _run_lock:
            run_state.update({"phase": "DDNS", "progress": 75})
        if cfg.get("ddns_enabled", True) and cfg.get("hw_ak") and cfg.get("hw_sk"):
            log_msg("开始 DDNS 同步 (华为云)")
            ddns_results, ddns_ok = do_ddns(cfg, selections)
            for rec in ddns_results:
                db_insert_ddns(rid, rec)
        elif not cfg.get("ddns_enabled", True):
            log_msg("DDNS已关闭, 跳过")
            ddns_ok = True
        else:
            log_msg("DDNS跳过: 未配置 HW_AK/HW_SK")
            ddns_ok = False
            error = "missing HW_AK/HW_SK"
        if stop_event.is_set():
            raise _Stopped()
        with _run_lock:
            run_state.update({"phase": "BARK", "progress": 90})
        domain = cfg["domain"].strip().rstrip(".")
        px = cfg.get("prefixes", {})
        yx_union = []
        for ip in selections["unicom"] + selections["telecom"] + selections["mobile"]:
            if ip not in yx_union:
                yx_union.append(ip)
        if not yx_union:
            yx_union = selections["bgp"]
        sections = []
        sections.append(("优选域名", f"{px.get('yx','yx')}.{domain}", yx_union))
        if selections["telecom"]:
            sections.append(("电信优选", f"{px.get('ct','ct')}.{domain}", selections["telecom"]))
        if selections["unicom"]:
            sections.append(("联通优选", f"{px.get('cu','cu')}.{domain}", selections["unicom"]))
        if selections["mobile"]:
            sections.append(("移动优选", f"{px.get('cm','cm')}.{domain}", selections["mobile"]))
        if selections["ipv6"]:
            sections.append(("IPV6优选", f"{px.get('ipv6','ipv6')}.{domain}", selections["ipv6"]))
        bark_status = send_bark(cfg, ddns_ok, sections, started_str)
        duration = (datetime.now() - started).total_seconds()
        summary = {"unicom": selections["unicom"], "telecom": selections["telecom"],
                   "mobile": selections["mobile"], "bgp": selections["bgp"], "ipv6": selections["ipv6"],
                   "yx_union": yx_union, "ddns": ddns_results, "source_total": fetched["total"],
                   "source_total6": fetched["total6"], "stage": stage_stats, "tcping_top": tcp_top,
                   "existing_dns": existing_info}
        with _run_lock:
            run_state.update({"status": "DONE" if ddns_ok else "FAILED", "phase": "DONE",
                              "progress": 100, "summary": summary})
        db_finish_run(rid, datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                      "done" if ddns_ok else "failed", duration, candidates_n, tested_n,
                      summary, "Success" if ddns_ok else "Failure", bark_status, error)
        log_msg(f"完成 用时{duration:.1f}s DDNS={'Success' if ddns_ok else 'Failure'} Bark={bark_status}")
    except _Stopped:
        stopped = True
        duration = (datetime.now() - started).total_seconds()
        log_msg("TEST STOPPED BY USER - 检测已终止")
        with _run_lock:
            run_state.update({"status": "STOPPED", "phase": "STOPPED", "progress": 100})
        db_finish_run(rid, datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                      "stopped", duration, candidates_n, tested_n,
                      {"unicom": selections["unicom"], "telecom": selections["telecom"],
                       "mobile": selections["mobile"], "bgp": selections["bgp"], "ipv6": selections["ipv6"]},
                      "Skipped", "skipped: stopped", "stopped by user")
    except Exception as e:
        import traceback
        traceback.print_exc()
        error = str(e)
        log_msg(f"运行失败: {e}")
        duration = (datetime.now() - started).total_seconds()
        # Same no-data guard on the failure path: no IP data -> no Bark push.
        _has_data = bool(selections.get("unicom") or selections.get("telecom") or
                         selections.get("mobile") or selections.get("bgp") or
                         selections.get("ipv6"))
        if _has_data:
            try:
                bark_status = send_bark(cfg, False, [("优选域名", f"{cfg.get('prefixes',{}).get('yx','yx')}.{cfg['domain']}", selections.get("unicom") or [])], started_str)
            except Exception:
                bark_status = "error"
        else:
            bark_status = "skipped: no data"
            log_msg("NO IP DATA - SKIP DDNS AND BARK 无 IP 数据，跳过 DDNS 与推送")
        with _run_lock:
            run_state.update({"status": "FAILED", "phase": "DONE", "progress": 100})
        db_finish_run(rid, datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                      "failed", duration, candidates_n, tested_n,
                      {"unicom": selections["unicom"], "telecom": selections["telecom"],
                       "mobile": selections["mobile"], "bgp": selections["bgp"], "ipv6": selections["ipv6"]},
                      "Failure", bark_status, error)

class _Stopped(Exception):
    pass

def start_run():
    with _run_lock:
        if run_state.get("status") == "running":
            return None
        run_state["logs"] = []
        run_state["summary"] = None
        run_state["tcping_top"] = None
    stop_event.clear()
    db_clear_results()
    t = threading.Thread(target=run_full, daemon=True)
    t.start()
    return True

def stop_run():
    with _run_lock:
        if run_state.get("status") != "running":
            return False
    stop_event.set()
    log_msg("收到终止请求, 正在停止检测...")
    return True

# ---------------- HTTP panel ----------------
HTML = """<!DOCTYPE html><html lang="zh-CN" data-theme="dark"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" type="image/svg+xml" href="/static/favicon.svg">
<title>Cloudflare 优选 IP + DDNS - NanoPi R4S</title>
<style>
:root[data-theme="dark"]{--bg:#070a07;--panel:#0e130e;--panel2:#111711;--text:#c9e6c9;--muted:#7ba37b;--accent:#00ff66;--cyan:#00e5ff;--warn:#ffb000;--bad:#ff3355;--border:#1e3a22;--input:#0a0f0a}
:root[data-theme="light"]{--bg:#eef2ee;--panel:#ffffff;--panel2:#f4f8f4;--text:#14210f;--muted:#5a6b5a;--accent:#007a33;--cyan:#0077aa;--warn:#b26a00;--bad:#c81e3a;--border:#c4d6c4;--input:#ffffff}
*{box-sizing:border-box}
body{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;background:var(--bg);color:var(--text);max-width:1180px;margin:0 auto;padding:12px 14px;font-size:13px;line-height:1.45}
body::before{content:"";position:fixed;inset:0;pointer-events:none;opacity:.05;background:repeating-linear-gradient(0deg,transparent 0 2px,#00ff66 2px 3px)}
header{display:flex;align-items:center;gap:12px;border:1px solid var(--border);background:var(--panel);padding:10px 14px;border-radius:4px}
header img.logo{width:44px;height:44px;border:1px solid var(--border);border-radius:4px;background:#000}
header h1{font-size:19px;margin:0;letter-spacing:1px}
header h1 .sub{color:var(--muted);font-size:12px}
header .spacer{flex:1}
h2{font-size:13px;margin:0 0 8px;color:var(--accent);letter-spacing:1px}
.card{border:1px solid var(--border);border-radius:4px;padding:10px 12px;margin:10px 0;background:var(--panel)}
label{display:block;font-size:11px;color:var(--muted);margin:0 0 2px}
input,textarea,select{width:100%;padding:5px 6px;background:var(--input);color:var(--text);border:1px solid var(--border);border-radius:2px;font-family:inherit;font-size:12px}
input:focus,textarea:focus,select:focus{outline:1px solid var(--accent)}
button{padding:7px 12px;margin:4px 4px 0 0;cursor:pointer;background:var(--panel2);color:var(--accent);border:1px solid var(--accent);border-radius:2px;font-family:inherit;font-size:12px;font-weight:700}
button:hover{background:var(--accent);color:#000}
button.danger{color:var(--bad);border-color:var(--bad)}
button.danger:hover{background:var(--bad);color:#fff}
button:disabled{opacity:.4;cursor:default}
.row{display:flex;gap:8px;margin-bottom:8px}
.row .field{flex:1;min-width:0}
.row .field.small{flex:0 0 64px}
.term{background:#000;color:#0f0;padding:10px;overflow:auto;max-height:300px;white-space:pre-wrap;font-size:12px;border:1px solid var(--border);border-radius:2px}
#logs{white-space:pre;overflow-x:auto}
#best{white-space:nowrap;overflow-x:auto}
table{border-collapse:collapse;width:100%}td,th{border:1px solid var(--border);padding:4px 6px;font-size:12px;text-align:left}
th{color:var(--cyan)}
td.ip-cell{cursor:pointer;color:var(--cyan)}
.badge{display:flex;align-items:center;gap:8px;padding:4px 8px;border:1px solid var(--border);border-radius:2px;background:var(--panel2);min-width:220px}
.badge .bar{flex:1;height:10px;background:#000;border:1px solid var(--border)}
.badge .bar i{display:block;height:100%;background:var(--accent);width:0%}
.badge .txt{font-weight:700;color:var(--accent);white-space:nowrap}
.layout{display:grid;grid-template-columns:330px 1fr;gap:10px;align-items:start}
.layout>div{min-width:0}
@media(max-width:800px){.layout{grid-template-columns:1fr}}
.mono{font-family:ui-monospace,Menlo,Consolas,monospace}
#toast{position:fixed;top:16px;left:16px;background:var(--accent);color:#000;padding:8px 12px;font-weight:700;display:none;border-radius:2px;z-index:9999}
input,select{text-align:center}
textarea{text-align:left}
.results-tbl td,.results-tbl th{text-align:center}
.card-head{display:flex;align-items:center;justify-content:space-between;gap:8px;margin:0 0 8px}
.card-head h2{margin:0}
.card-head button{margin:0 0 0 4px}
.card-head .head-btns{display:flex;gap:4px}
.status-row{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin:0 0 4px}
.status-row #progress,.status-row #srcTotal{margin:0}
.status-row #srcTotal{white-space:nowrap}
.err{color:var(--bad);font-weight:700}
</style></head><body>
<header>
<img class="logo" src="/static/logo.svg" alt="MUSE LOGO">
<div><h1>Cloudflare 优选 IP + DDNS <span class="sub">NanoPi R4S</span></h1>
<div style="color:var(--muted);font-size:11px">DOMAIN: <b id="domainShow" style="color:var(--text)"></b> · LAN ONLY · <span id="cronNext"></span></div></div>
<div class="spacer"></div>
<div class="badge" id="statusBadge"><div class="bar"><i id="barFill"></i></div><span class="txt" id="badgeText">IDLE 0%</span></div>
<button id="themeBtn" onclick="toggleTheme()">LIGHT</button>
</header>
<div class="layout">
<div>
<div class="card"><h2>SETTINGS // 设置</h2>
<form id="cfgForm" onsubmit="saveCfg(event)">
<div class="row"><div class="field"><label>公网域名 DOMAIN</label><input name="domain"></div><div class="field small"><label>TTL</label><input name="ttl" type="number"></div></div>
<div class="row"><div class="field"><label>优选数量 COUNT</label><input name="preferred_count" type="number" min="1" max="10"></div><div class="field"><label>并发 CONCURRENCY</label><input name="concurrency" type="number" min="1" max="50"></div><div class="field"><label>端口 PORT</label><input name="port" type="number"></div></div>
<div class="row"><div class="field"><label>下载大小 MB</label><input name="download_size_mb" type="number" min="1" max="50"></div><div class="field"><label>轮数 ROUNDS</label><input name="rounds" type="number" min="1" max="5"></div><div class="field"><label>CRON 开关</label><select name="cron_enabled"><option value="false">关闭 OFF</option><option value="true">开启 ON</option></select></div></div>
<div class="row"><div class="field"><label>淘汰丢包 % ELIM LOSS</label><input name="elim_loss_pct" type="number" min="0" max="100"></div><div class="field"><label>淘汰延迟 MS LATENCY</label><input name="elim_latency_ms" type="number" min="50" max="2000"></div><div class="field"><label>测速数量 SPEED COUNT</label><input name="speedtest_count" type="number" min="1" max="30"></div><div class="field"><label>慢启时间 S SLOWSTART</label><input name="slowstart_secs" type="number" min="0" max="30"></div></div>
<div class="row"><div class="field"><label style="color:var(--muted)">注: 电信/移动按每个 IP 源取第一个, 不受优选数量 COUNT 限制; 仅联通本地测速后按评分取前 N 个。</label></div></div>
<div class="row"><div class="field"><label>CRON 表达式 (例 0 */6 * * *)</label><input name="cron_expr" placeholder="空=手动"></div></div>
<div class="row"><div class="field"><label>IPV4 开关</label><select name="ipv4_enabled"><option value="true">开启 ON</option><option value="false">关闭 OFF</option></select></div><div class="field"><label>IPV6 开关</label><select name="ipv6_enabled"><option value="true">开启 ON</option><option value="false">关闭 OFF</option></select></div><div class="field"><label>DDNS 开关</label><select name="ddns_enabled"><option value="true">开启 ON</option><option value="false">关闭 OFF</option></select></div></div>
<div class="row"><div class="field"><label>优选前缀 YX</label><input name="prefix_yx"></div><div class="field"><label>电信前缀 CT</label><input name="prefix_ct"></div><div class="field"><label>联通前缀 CU</label><input name="prefix_cu"></div><div class="field"><label>移动前缀 CM</label><input name="prefix_cm"></div><div class="field"><label>IPV6前缀 AAAA</label><input name="prefix_ipv6"></div></div>
<div class="row"><div class="field"><label>IP源 SOURCES (每行一个 URL)</label><textarea name="sources" rows="8"></textarea></div></div>
<div class="row"><div class="field"><label>HW_AK</label><input name="hw_ak" autocomplete="off"></div><div class="field"><label>HW_SK</label><input name="hw_sk" type="password" autocomplete="off"></div></div>
<div class="row"><div class="field"><label>BARK TOKEN</label><input name="bark_token" type="password" autocomplete="off"></div></div>
<div id="cronErr" class="err"></div>
<button type="submit">SAVE SETTINGS // 保存设置</button><span id="saveMsg"></span>
</form></div>
<div class="card"><h2>IP SOURCE STATS // IP源统计</h2><div id="srcStats">—</div>
<button onclick="fetchSources()">FETCH SOURCES // 拉取 IP 源</button></div>
</div>
<div>
<div class="card"><div class="card-head"><h2>RUN // 运行</h2><span class="head-btns"><button id="startBtn" onclick="startRun()">START TEST + DDNS // 开始测试</button><button id="stopBtn" class="danger" onclick="stopRun()" style="display:none">STOP // 终止检测</button><button onclick="refreshManual()">REFRESH // 刷新</button></span></div>
<div class="status-row"><div id="progress" class="mono">PROGRESS: -% PHASE: - STATUS: -</div><div id="srcTotal" class="mono" style="color:var(--cyan);font-size:12px">IP源合计: —</div></div><pre class="term" id="logs">等待运行…</pre></div>
<div class="card"><h2>CURRENT BEST // 当前最优</h2><div class="term" id="best">—</div></div>
<div class="card"><h2>RECENT RESULTS // 最近结果 (双击 IP 复制)</h2><div id="results">—</div></div>
<div class="card"><h2>TCPING TOP IPV4 # 10 // TCPing 前 10</h2><div id="tcpingTop">—</div></div>
<div class="card"><div class="card-head"><h2>DDNS HISTORY // DDNS 历史</h2><button onclick="clearHistory()">CLEAR // 清除记录</button></div>
<div class="term" id="history">—</div></div>
</div></div>
<div id="toast"></div>
<script>
let cfg={};
function up(s){return String(s||'').replace(/\\b(unicom|telecom|mobile|cucc|ctcc|cmcc|bgp|ipv6)\\b/gi,m=>m.toUpperCase());}
function fmtLat(v){return (v===null||v===undefined||v==='')?'—':Number(v).toFixed(2);}
async function api(p,o){let r=await fetch(p,o);return r.json();}
function applyTheme(t){document.documentElement.setAttribute('data-theme',t);document.getElementById('themeBtn').textContent=t==='dark'?'LIGHT':'DARK';try{localStorage.setItem('cf-theme',t);}catch(e){}}
async function toggleTheme(){let t=document.documentElement.getAttribute('data-theme')==='dark'?'light':'dark';applyTheme(t);try{await api('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({theme:t})});}catch(e){}}
async function loadCfg(){cfg=await api('/api/config');document.getElementById('domainShow').textContent=cfg.domain||'';
let saved=null;try{saved=localStorage.getItem('cf-theme');}catch(e){}
applyTheme(saved||cfg.theme||'dark');
let f=document.getElementById('cfgForm');let m={domain:cfg.domain,preferred_count:cfg.preferred_count,concurrency:cfg.concurrency,port:cfg.port,download_size_mb:cfg.download_size_mb,rounds:cfg.rounds,elim_loss_pct:cfg.elim_loss_pct,elim_latency_ms:cfg.elim_latency_ms,speedtest_count:cfg.speedtest_count,slowstart_secs:cfg.slowstart_secs,ttl:cfg.ttl,cron_enabled:String(!!cfg.cron_enabled),cron_expr:cfg.cron_expr||'',ipv4_enabled:String(cfg.ipv4_enabled),ipv6_enabled:String(cfg.ipv6_enabled),ddns_enabled:String(cfg.ddns_enabled),prefix_yx:cfg.prefixes.yx,prefix_ct:cfg.prefixes.ct,prefix_cu:cfg.prefixes.cu,prefix_cm:cfg.prefixes.cm,prefix_ipv6:cfg.prefixes.ipv6,sources:(cfg.sources||[]).join('\\n'),hw_ak:cfg.hw_ak,hw_sk:cfg.hw_sk,bark_token:cfg.bark_token};
for(let k in m){if(f[k])f[k].value=m[k];}}
async function saveCfg(e){e.preventDefault();document.getElementById('cronErr').textContent='';let f=new FormData(e.target);let body={domain:f.get('domain'),preferred_count:+f.get('preferred_count'),concurrency:+f.get('concurrency'),port:+f.get('port'),download_size_mb:+f.get('download_size_mb'),rounds:+f.get('rounds'),elim_loss_pct:+f.get('elim_loss_pct'),elim_latency_ms:+f.get('elim_latency_ms'),speedtest_count:+f.get('speedtest_count'),slowstart_secs:+f.get('slowstart_secs'),ttl:+f.get('ttl'),cron_enabled:f.get('cron_enabled')==='true',cron_expr:(f.get('cron_expr')||'').trim(),ipv4_enabled:f.get('ipv4_enabled')==='true',ipv6_enabled:f.get('ipv6_enabled')==='true',ddns_enabled:f.get('ddns_enabled')==='true',prefixes:{yx:f.get('prefix_yx'),ct:f.get('prefix_ct'),cu:f.get('prefix_cu'),cm:f.get('prefix_cm'),ipv6:f.get('prefix_ipv6')},sources:f.get('sources').split('\\n').map(s=>s.trim()).filter(Boolean),hw_ak:f.get('hw_ak'),hw_sk:f.get('hw_sk'),bark_token:f.get('bark_token')};
let r=await api('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
if(r.ok){document.getElementById('saveMsg').textContent='SAVED // 已保存';showToast('SAVED // 已保存');loadCfg();}
else{document.getElementById('cronErr').textContent=r.error||'SAVE FAILED';document.getElementById('saveMsg').textContent='';showToast('SAVE FAILED // 保存失败: '+(r.error||''));}}
async function startRun(){showToast('TEST STARTED // 开始测试');let r=await api('/api/run',{method:'POST'});if(!r.ok){showToast('START FAILED // 开始失败: '+(r.error||''));}refreshAll();}
async function stopRun(){let r=await api('/api/stop',{method:'POST'});showToast(r.ok?'STOPPING... // 正在终止':'STOP FAILED');refreshAll();}
async function clearHistory(){let r=await api('/api/history/clear',{method:'POST'});if(r.ok){document.getElementById('history').textContent='—';document.getElementById('tcpingTop').textContent='—';showToast('HISTORY CLEARED // 记录已清除');}refreshAll();}
let _toastTimer=null;function showToast(t){let el=document.getElementById('toast');el.textContent=t;el.style.display='block';if(_toastTimer)clearTimeout(_toastTimer);_toastTimer=setTimeout(()=>{el.style.display='none';},2000);}
async function fetchSources(){let r=await api('/api/sources');let h='';
if(r.per_source){for(let s of r.per_source){h+='<div>'+s.url+'</div><div>IPV4: CT '+s.counts.ctcc+' CU '+s.counts.cucc+' CM '+s.counts.cmcc+' BGP '+s.counts.bgp+' | IPV6: CT '+s.counts6.ctcc+' CU '+s.counts6.cucc+' CM '+s.counts6.cmcc+' BGP '+s.counts6.bgp+'</div>';}}
h+='<div>TOTAL IPV4: CT '+r.total.ctcc+' CU '+r.total.cucc+' CM '+r.total.cmcc+' BGP '+r.total.bgp+' | TOTAL IPV6: '+r.ipv6+'</div>';
if(r.errors&&r.errors.length)h+='<div class="err">'+r.errors.join('<br>')+'</div>';
document.getElementById('srcStats').innerHTML=h;
document.getElementById('srcTotal').textContent='IP源合计: IPV4 CT '+r.total.ctcc+' CU '+r.total.cucc+' CM '+r.total.cmcc+' BGP '+r.total.bgp+' | IPV6 CT '+r.total6.ctcc+' CU '+r.total6.cucc+' CM '+r.total6.cmcc+' BGP '+r.total6.bgp;}
function barkShort(s){if(!s)return 'Skipped';if(/skipped/i.test(s))return 'Skipped';if(/code=200|HTTP 200/.test(s))return 'Success';return 'Failure';}
function runShort(s){if(s==='done'||s==='DONE')return 'Success';if(s==='failed'||s==='FAILED')return 'Failure';if(s==='stopped'||s==='STOPPED')return 'Stopped';return String(s||'').toUpperCase();}
async function refreshAll(){let s=await api('/api/status');
let st=String(s.status||'IDLE').toUpperCase();let ph=String(s.phase||'').toUpperCase()||st;
document.getElementById('barFill').style.width=(s.progress||0)+'%';
document.getElementById('badgeText').textContent=st+' '+(s.progress||0)+'%';
document.getElementById('progress').textContent='PROGRESS: '+(s.progress||0)+'% PHASE: '+ph+' STATUS: '+st;
document.getElementById('logs').textContent=up((s.logs||[]).join('\\n'))||'等待运行…';
document.getElementById('stopBtn').style.display=s.status==='running'?'':'none';
document.getElementById('startBtn').disabled=s.status==='running';
document.getElementById('cronNext').textContent=s.next_run?('NEXT RUN: '+s.next_run):'CRON: OFF';
if(s.source_total){let t=s.source_total,t6=s.source_total6||{};document.getElementById('srcTotal').textContent='IP源合计: IPV4 CT '+(t.ctcc||0)+' CU '+(t.cucc||0)+' CM '+(t.cmcc||0)+' BGP '+(t.bgp||0)+' | IPV6 CT '+(t6.ctcc||0)+' CU '+(t6.cucc||0)+' CM '+(t6.cmcc||0)+' BGP '+(t6.bgp||0);}
if(s.summary){let b='';let yx=s.summary.yx_union||s.summary.unicom||[];b+='<b>YX ('+yx.length+')</b>: '+yx.join(', ')+'<br>';for(let k of ['unicom','telecom','mobile','bgp','ipv6']){b+='<b>'+k.toUpperCase()+'</b>: '+((s.summary[k]||[]).join(', ')||'—')+'<br>';}if(s.summary.stage){let st=s.summary.stage;b+='<b>STAGE</b>: TCPING '+st.tested+' TESTED / '+st.survivors+' SURVIVORS (ELIM LOSS '+st.elim_loss+' LATENCY '+st.elim_latency+') | SPEEDTEST '+st.stage2_tested+' TESTED<br>';}document.getElementById('best').innerHTML=b;}
let res=await api('/api/results');let box=document.getElementById('results');
if(res.rows&&res.rows.length){box.innerHTML='<table class="results-tbl"><tr><th>IP</th><th>CARRIER</th><th>LATENCY (MS)</th><th>SPEED (MB/S)</th><th>SCORE</th><th>ROUNDS</th></tr>'+res.rows.map(r=>'<tr><td class="ip-cell" data-ip="'+r.ip+'">'+r.ip+'</td><td>'+String(r.carrier||'').toUpperCase()+'</td><td>'+fmtLat(r.latency_ms)+'</td><td>'+(r.speed_bps?((r.speed_bps/1000000).toFixed(2)):'—')+'</td><td>'+(r.score!==null&&r.score!==undefined?Number(r.score).toFixed(2):'—')+'</td><td>'+r.rounds_ok+'/'+r.rounds_total+'</td></tr>').join('')+'</table>';
box.querySelectorAll('.ip-cell').forEach(el=>{el.addEventListener('dblclick',()=>{let ip=el.getAttribute('data-ip');if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(ip).then(()=>showToast('COPIED: '+ip));}else{let ta=document.createElement('textarea');ta.value=ip;document.body.appendChild(ta);ta.select();document.execCommand('copy');ta.remove();showToast('COPIED: '+ip);}});});}
else{box.innerHTML='—';}
let tt=s.tcping_top||(s.summary&&s.summary.tcping_top)||null;if(tt){tt=tt.filter(r=>r.ip&&r.ip.indexOf(':')<0);}let tb=document.getElementById('tcpingTop');
if(tt&&tt.length){tb.innerHTML='<table class="results-tbl"><tr><th>IP</th><th>TEST 01</th><th>TEST 02</th><th>TEST 03</th><th>AVERAGE</th></tr>'+tt.map(r=>{let t=r.rounds||[];let c=i=>{let v=t[i];return (v===null||v===undefined)?'—':Number(v).toFixed(2);};return '<tr><td class="ip-cell" data-ip="'+r.ip+'">'+r.ip+'</td><td>'+c(0)+'</td><td>'+c(1)+'</td><td>'+c(2)+'</td><td>'+fmtLat(r.avg)+'</td></tr>';}).join('')+'</table>';
tb.querySelectorAll('.ip-cell').forEach(el=>{el.addEventListener('dblclick',()=>{let ip=el.getAttribute('data-ip');if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(ip).then(()=>showToast('COPIED: '+ip));}else{let ta=document.createElement('textarea');ta.value=ip;document.body.appendChild(ta);ta.select();document.execCommand('copy');ta.remove();showToast('COPIED: '+ip);}});});}
else{tb.innerHTML='—';}
let h=await api('/api/history');let hb=document.getElementById('history');
if(h.runs&&h.runs.length){hb.textContent=h.runs.map(r=>'#'+r.id+' '+r.started_at+' SpeedTest:'+runShort(r.status)+' & Bark:'+barkShort(r.bark_status)).join('\\n');}
else{hb.textContent='—';}}
async function refreshManual(){showToast('REFRESHING... // 正在刷新');await refreshAll();showToast('REFRESHED // 已刷新');}
loadCfg();refreshAll();setInterval(()=>{refreshAll();},3000);
</script></body></html>
"""

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(f"{self.client_address[0]} {fmt % args}", flush=True)
    def _json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def _html(self):
        data = HTML.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def _static(self, path, ctype):
        try:
            with open(path, "rb") as f:
                data = f.read()
        except Exception:
            self._json({"error": "not found"}, 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        if self.path == "/" or self.path.startswith("/?"):
            self._html(); return
        if self.path == "/static/logo.svg":
            self._static(os.path.join(STATIC_DIR, "logo.svg"), "image/svg+xml"); return
        if self.path in ("/static/favicon.svg", "/favicon.svg"):
            self._static(os.path.join(STATIC_DIR, "favicon.svg"), "image/svg+xml"); return
        if self.path == "/favicon.ico":
            self._static(os.path.join(STATIC_DIR, "favicon.svg"), "image/svg+xml"); return
        if self.path == "/api/health":
            self._json({"ok": True}); return
        if self.path == "/api/config":
            self._json(masked_config(load_config())); return
        if self.path == "/api/sources":
            cfg = load_config()
            fetched = fetch_sources(cfg)
            self._json({"total": fetched["total"], "total6": fetched["total6"],
                        "ipv6": len(fetched["ipv6"]),
                        "errors": fetched["errors"], "per_source": fetched["per_source"],
                        "sample": {k: v[:3] for k, v in fetched["merged"].items()}}); return
        if self.path == "/api/status":
            with _run_lock:
                self._json(dict(run_state)); return
        if self.path == "/api/results":
            # Latest run only: IPv4 first (score desc, capped at
            # speedtest_count), then IPv6 (score desc, same cap).
            cfg = load_config()
            st_count = max(1, int(cfg.get("speedtest_count", 10)))
            con = sqlite3.connect(DB_PATH); con.row_factory = sqlite3.Row
            cur = con.cursor()
            latest = cur.execute("SELECT MAX(run_id) FROM results").fetchone()[0]
            rows = []
            if latest is not None:
                all_rows = []
                for r in cur.execute("SELECT * FROM results WHERE run_id=?", (latest,)).fetchall():
                    d = dict(r)
                    if d.get("latency_ms") is not None:
                        d["latency_ms"] = round(float(d["latency_ms"]), 2)
                    all_rows.append(d)
                v4 = sorted([d for d in all_rows if d.get("version") == 4],
                            key=lambda d: -(d.get("score") or 0))[:st_count]
                v6 = sorted([d for d in all_rows if d.get("version") == 6],
                            key=lambda d: -(d.get("score") or 0))[:st_count]
                rows = v4 + v6
            con.close()
            self._json({"rows": rows}); return
        if self.path == "/api/history":
            con = sqlite3.connect(DB_PATH); con.row_factory = sqlite3.Row
            cur = con.cursor()
            cur.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 20")
            runs = [dict(r) for r in cur.fetchall()]
            cur.execute("SELECT * FROM ddns_history ORDER BY id DESC LIMIT 50")
            ddns = [dict(r) for r in cur.fetchall()]
            con.close()
            self._json({"runs": runs, "ddns": ddns}); return
        self._json({"error": "not found"}, 404)
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode() or "{}")
        except Exception:
            body = {}
        if self.path == "/api/config":
            cfg = load_config()
            for k, v in body.items():
                if k in SECRET_FIELDS and v in ("", "***"):
                    continue
                if k == "prefixes" and isinstance(v, dict):
                    cfg["prefixes"].update(v)
                else:
                    cfg[k] = v
            for k in ("preferred_count", "concurrency", "port", "download_size_mb", "rounds", "ttl",
                      "elim_loss_pct", "elim_latency_ms", "speedtest_count", "slowstart_secs"):
                try:
                    cfg[k] = int(cfg[k])
                except Exception:
                    cfg[k] = DEFAULT_CONFIG[k]
            cfg["preferred_count"] = max(1, min(10, cfg["preferred_count"]))
            cfg["concurrency"] = max(1, min(50, cfg["concurrency"]))
            cfg["rounds"] = max(1, min(5, cfg["rounds"]))
            cfg["download_size_mb"] = max(1, min(50, cfg["download_size_mb"]))
            cfg["elim_loss_pct"] = max(0, min(100, cfg["elim_loss_pct"]))
            cfg["elim_latency_ms"] = max(50, min(2000, cfg["elim_latency_ms"]))
            cfg["speedtest_count"] = max(1, min(30, cfg["speedtest_count"]))
            cfg["slowstart_secs"] = max(0, min(30, cfg["slowstart_secs"]))
            if cfg.get("cron_enabled") and (cfg.get("cron_expr") or "").strip():
                ok, err = cron_validate(cfg["cron_expr"])
                if not ok:
                    self._json({"ok": False, "error": err}); return
            if cfg.get("theme") not in ("dark", "light"):
                cfg["theme"] = "dark"
            save_config(cfg)
            self._json({"ok": True}); return
        if self.path == "/api/run":
            if not start_run():
                self._json({"ok": False, "error": "already running"}); return
            self._json({"ok": True}); return
        if self.path == "/api/stop":
            if stop_run():
                self._json({"ok": True}); return
            self._json({"ok": False, "error": "not running"}); return
        if self.path == "/api/history/clear":
            db_clear_history()
            with _run_lock:
                run_state["tcping_top"] = None
                if run_state.get("summary") is not None:
                    run_state["summary"]["tcping_top"] = None
            self._json({"ok": True}); return
        self._json({"error": "not found"}, 404)

def main():
    init_db()
    cfg = load_config()
    if not os.path.exists(CONFIG_PATH):
        save_config(cfg)
    print(f"cf-optimizer listening on 0.0.0.0:{PORT} domain={cfg.get('domain')}", flush=True)
    t = threading.Thread(target=cron_thread, daemon=True)
    t.start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.serve_forever()

if __name__ == "__main__":
    main()
