#!/usr/bin/env python3
# Part of the vpngate-home skill package -- see ../SKILL.md for the full playbook.
"""Build a Mihomo (Clash) config from the VPN Gate node list: per-country pool +
url-test auto-switch group.

Pipeline: fetch CSV (online from the VPN Gate API, or a local snapshot via --csv)
-> filter by --country -> Score pre-rank (wider candidate net) -> fast IP reputation
check -> main pool ranks clean first, then proxy-only nodes (demoted, not excluded);
hosting=true (datacenter range) is the ONLY hard flag: those are spares used ONLY to
top the pool up to --min-main -> generate YAML. (Soft rule set by user 2026-12-09:
ip-api "proxy" fires on nearly every public VPN exit, so it must not exclude.)

IP check (added 2026-12-09): single source = ip-api.com /batch (proxy/hosting flags),
batched POSTs of at most 100 IPs per request for all candidates. Why single source
(verified 2026-12-09 from this egress): proxycheck.io free quota is per-IP and already
exhausted on the shared egress IP; getipintel rejects gmail contact addresses
(code -5); ipwho.is free tier no longer returns its security flags. So this is ONE
library's word, not a cross-check -- ip-api "proxy" roughly means "seen as VPN/proxy
exit", "hosting" means datacenter range. A second source can be plugged into
ip_check() later without touching the ranking code.

Failure policy: any check failure/timeout degrades to plain Score order (verdict=None),
logged in the summary JSON + stderr. The check has a hard time budget and never blocks
generation. Disable entirely with VPNGATE_IP_CHECK=0. Time budget via
VPNGATE_IP_CHECK_BUDGET (seconds; legacy name VPNGATE_CHECK_BUDGET still honored).
Results are cached 6h in ip_check_cache.json next to this script (keeps ip-api's
45 req/min free limit comfortably away; one refresh = one batch request).

Safety: if a run yields zero usable nodes the script exits non-zero and does NOT
overwrite the previous output file. Output YAML and the cache JSON are written
atomically (.tmp + os.replace). stdout carries only the JSON summary; all
diagnostics go to stderr.
"""
import argparse, base64, csv, hashlib, io, re, sys, json, os, time
import urllib.request, urllib.error

# HTTPS only, deliberately no plain-HTTP fallback: list contents are not
# just displayed -- harvest.py feeds node configs to a real openvpn binary
# and builds gateway configs from them, so a MITM-poisoned list is an
# attack vector, not a data-quality issue. If your egress cannot reach
# the HTTPS endpoint, the fetch fails loudly and the previous config
# stays in place.
API_URLS = ("https://www.vpngate.net/api/iphone/",)
FETCH_TIMEOUT = 30          # seconds per attempt, for the online CSV fetch
CAND_EXTRA = 6              # candidate net = TOP_N + CAND_EXTRA, so demotion has material to work with
BATCH_MAX = 100             # ip-api /batch hard limit per request
CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ip_check_cache.json")
CACHE_TTL = 6 * 3600

CHECK_ENABLED = os.environ.get("VPNGATE_IP_CHECK", "1") != "0"
CHECK_BUDGET = float(os.environ.get("VPNGATE_IP_CHECK_BUDGET")
                     or os.environ.get("VPNGATE_CHECK_BUDGET", "25"))  # seconds, whole check stage


def fetch_csv_text(csv_path):
    """Return the raw VPN Gate CSV text, from a local snapshot or online.
    Online fetch failure is fatal: exit non-zero instead of silently reusing
    stale data (stale nodes are worse than a loud failure -- cron keeps the
    last good subscription because we never overwrite on failure)."""
    if csv_path:
        with open(csv_path, "rb") as f:
            return f.read().decode("utf-8", errors="replace")
    last_err = None
    for url in API_URLS:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except Exception as e:
            last_err = e
            print("WARN: fetch from %s failed (%s)" % (url, e), file=sys.stderr)
    print("ERROR: failed to fetch VPN Gate list from all endpoints: %s" % last_err,
          file=sys.stderr)
    sys.exit(1)


def parse_rows(raw, country):
    lines = [l for l in raw.splitlines() if l and not l.startswith("*")]
    lines = [l[1:] if l.startswith("#") else l for l in lines]
    reader = csv.DictReader(io.StringIO("\n".join(lines)))
    rows = []
    for r in reader:
        if r.get("CountryShort") != country:
            continue
        try:
            score = int(r["Score"]); speed = int(r["Speed"]); sess = int(r["NumVpnSessions"])
        except Exception:
            continue
        rows.append((score, speed, sess, r))
    rows.sort(key=lambda x: -x[0])
    # The same physical server sometimes appears as several rows (same IP,
    # different ports/hostnames). Keep only the highest-Score row per IP so one
    # box cannot eat several pool slots (and one IP is reputation-checked once).
    seen = set()
    deduped = []
    for item in rows:
        ip = item[3].get("IP")
        if ip in seen:
            continue
        seen.add(ip)
        deduped.append(item)
    return deduped


# ---------------- fast IP reputation check (single source: ip-api.com batch) ----------------

def _load_cache():
    try:
        with open(CACHE_PATH) as f:
            return json.load(f)
    except Exception:
        return {}

def _save_cache(cache):
    # Prune expired entries on save so the file cannot grow without bound,
    # and write atomically so overlapping cron runs cannot corrupt it.
    now = time.time()
    cache = {ip: ent for ip, ent in cache.items()
             if now - ent.get("ts", 0) < CACHE_TTL}
    # Temp name carries the pid: two country runs in the same cron minute would
    # otherwise share one .tmp and stomp each other. Clean up on failure.
    tmp = "%s.tmp.%d" % (CACHE_PATH, os.getpid())
    try:
        with open(tmp, "w") as f:
            json.dump(cache, f)
        os.replace(tmp, CACHE_PATH)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass

def ip_check(ips):
    """Return (verdicts, degraded, elapsed).
    verdicts: ip -> {"flagged": bool, "proxy": bool, "hosting": bool} or None if unknown.
    flagged = hosting ONLY (soft rule, 2026-12-09); proxy is kept as a separate field
    and only demotes within the main pool. Any failure -> all unknown + degraded=True.
    """
    t0 = time.monotonic()
    ips = list(dict.fromkeys(ips))  # one verdict per unique IP, however often listed
    verdicts = {ip: None for ip in ips}
    if not CHECK_ENABLED:
        print("WARN: IP check disabled via VPNGATE_IP_CHECK=0; ranking by Score only",
              file=sys.stderr)
        return verdicts, True, 0.0
    cache = _load_cache()
    now = time.time()
    todo = []
    for ip in ips:
        ent = cache.get(ip)
        if ent and now - ent.get("ts", 0) < CACHE_TTL:
            v = dict(ent["v"])
            v["flagged"] = bool(v.get("hosting"))  # normalize pre-soft-rule cache entries
            verdicts[ip] = v
        else:
            todo.append(ip)
    if todo:
        try:
            for i in range(0, len(todo), BATCH_MAX):
                chunk = todo[i:i + BATCH_MAX]
                body = json.dumps([{"query": ip} for ip in chunk]).encode()
                # ip-api's free tier is plain HTTP only (HTTPS is a paid
                # feature). Accepted: verdicts only affect ranking, never
                # admission to execute anything; a spoofed answer can at
                # worst mis-rank nodes for one cycle.
                req = urllib.request.Request(
                    "http://ip-api.com/batch?fields=query,status,proxy,hosting",
                    data=body, headers={"Content-Type": "application/json"})
                timeout = max(1.0, min(15.0, CHECK_BUDGET - (time.monotonic() - t0)))
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if not isinstance(data, list):
                    raise ValueError("ip-api batch returned non-list: %s"
                                     % type(data).__name__)
                for item in data:
                    if not isinstance(item, dict):
                        continue
                    ip = item.get("query")
                    if ip in verdicts and item.get("status") == "success":
                        v = {"flagged": bool(item.get("hosting")),
                             "proxy": bool(item.get("proxy")),
                             "hosting": bool(item.get("hosting"))}
                        verdicts[ip] = v
                        cache[ip] = {"ts": now, "v": v}
            _save_cache(cache)
        except Exception as e:
            print("WARN: IP check failed (%s); ranking by Score only" % e, file=sys.stderr)
            return {ip: None for ip in ips}, True, time.monotonic() - t0
    elapsed = time.monotonic() - t0
    degraded = any(v is None for v in verdicts.values())
    if degraded:
        print("WARN: IP check partial (some IPs unknown); unknown IPs rank between "
              "clean and flagged", file=sys.stderr)
    return verdicts, degraded, elapsed


def parse_ovpn(b64):
    cfg = base64.b64decode(b64).decode("utf-8", errors="replace")
    def block(tag):
        m = re.search(r"<%s>\s*(.*?)\s*</%s>" % (tag, tag), cfg, re.S)
        return m.group(1).strip() if m else None
    remote = re.search(r"^remote\s+(\S+)\s+(\d+)", cfg, re.M)
    proto = re.search(r"^proto\s+(\w+)", cfg, re.M)
    cipher = re.search(r"^cipher\s+(\S+)", cfg, re.M)
    auth = re.search(r"^auth\s+(\S+)", cfg, re.M)
    return {
        "server": remote.group(1) if remote else None,
        "port": int(remote.group(2)) if remote else 1194,
        "proto": (proto.group(1).lower() if proto else "tcp"),
        "cipher": cipher.group(1) if cipher else "AES-128-CBC",
        "auth": auth.group(1).upper() if auth else "SHA1",
        "ca": block("ca"), "cert": block("cert"), "key": block("key"),
    }

def yq(s, indent):
    pad = " " * indent
    return "\n".join(pad + l for l in s.splitlines())


def clean_name_part(s, limit=24):
    """Whitelist-clean a node-supplied string for use inside a quoted YAML
    name: quotes/backslashes/control chars from a hostile or odd HostName
    must not break (or inject into) the generated config."""
    s = re.sub(r"[^A-Za-z0-9._-]", "-", str(s or ""))
    s = re.sub(r"-{2,}", "-", s).strip("-._")[:limit].strip("-._")
    return s or "node"


def node_name(country, r):
    """The ONE node naming rule (build_clash + harvest share it): cleaned
    hostname truncated to 24 chars PLUS a 4-hex suffix hashed from IP +
    full hostname, so same-prefix nodes never collide after truncation
    (Mihomo rejects/overwrites duplicate proxy names)."""
    host = str(r.get("HostName", "")).replace("public-vpn", "pubvpn")
    suffix = hashlib.sha1(
        ("%s|%s" % (r.get("IP", ""), host)).encode()).hexdigest()[:4]
    return "%s-%s-%s" % (country, clean_name_part(host), suffix)


_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:-]+$")


def safe_token(s):
    """True if a node-supplied scalar (server/cipher/auth) is safe to emit
    unquoted into YAML; anything else means skip the node, not sanitize
    silently into a different value."""
    return bool(s) and bool(_TOKEN_RE.match(str(s)))


def tier_tag(v):
    """Residential-vs-datacenter label prefixed to each node name, from the
    ip-api verdict: clean residential, residential but already seen as a VPN
    exit, datacenter (hosting), or unknown because the check degraded.
    Plain text only -- the user asked for no icons in node names."""
    if v is None:
        return "[未知]-"
    if v["hosting"]:
        return "[机房]-"
    if v["proxy"]:
        return "[家宽VPN]-"
    return "[纯净家宽]-"


def main():
    ap = argparse.ArgumentParser(
        description="Build a Mihomo subscription from the VPN Gate node list.")
    ap.add_argument("--country", default="JP",
                    help="country code to build the pool for (default: JP)")
    ap.add_argument("--out", default=None,
                    help="output YAML path (default: vpngate-{country}.yaml)")
    ap.add_argument("--top-n", type=int, default=8,
                    help="main pool size (default: 8)")
    ap.add_argument("--min-main", type=int, default=3,
                    help="main pool floor; hosting-flagged spares only top up to this "
                         "(default: 3)")
    ap.add_argument("--csv", default=None,
                    help="local VPN Gate CSV snapshot to read instead of fetching online")
    ap.add_argument("--tcp-only", action="store_true",
                    help="drop proto: udp nodes (needed when the dialer front cannot carry UDP, e.g. form 4 Worker front)")
    args = ap.parse_args()

    country = args.country.upper()
    top_n = args.top_n
    min_main = args.min_main
    out_path = args.out or "vpngate-%s.yaml" % country.lower()

    raw = fetch_csv_text(args.csv)
    rows = parse_rows(raw, country)
    pub = [x for x in rows if x[3]["HostName"].startswith("public-vpn")]
    oth = [x for x in rows if not x[3]["HostName"].startswith("public-vpn")]
    # Wider candidate net than the final pool, keeping the public-vpn preference:
    # up to 6 public, and whatever public is short of that quota is backfilled
    # from the others, up to TOP_N+CAND_EXTRA total. (Countries with few or no
    # public-vpn nodes used to silently lose up to 6 candidate slots here.)
    cand_n = top_n + CAND_EXTRA
    picked_pub = pub[:min(6, cand_n)]
    rows = picked_pub + oth[:cand_n - len(picked_pub)]
    rows.sort(key=lambda x: -x[0])

    if args.tcp_only:
        kept = []
        for item in rows:
            try:
                if parse_ovpn(item[3]["OpenVPN_ConfigData_Base64"])["proto"] == "udp":
                    continue
            except Exception:
                pass
            kept.append(item)
        rows = kept

    verdicts, check_degraded, check_elapsed = ip_check([r["IP"] for (_, _, _, r) in rows])

    def _tier(item):
        """0 clean (proxy&hosting false) -> 1 proxy-only (demoted, stays in main pool)
        -> 2 unknown (check degraded) -> 3 hosting=true (hard flag, spare tier)."""
        v = verdicts.get(item[3]["IP"])
        if v is None:
            return 2
        if v["hosting"]:
            return 3
        return 1 if v["proxy"] else 0

    # Main pool: clean first, then proxy-only, then unknown -- each tier by Score.
    # Hosting-flagged nodes are spares, only topping the pool up to MIN_MAIN.
    ordered = sorted(rows, key=lambda x: (_tier(x), -x[0]))
    main_pool = [x for x in ordered if _tier(x) < 3][:top_n]
    spares = []
    if len(main_pool) < min_main:
        flagged_sorted = sorted((x for x in rows if _tier(x) == 3), key=lambda x: -x[0])
        spares = flagged_sorted[: min_main - len(main_pool)]
    rows = main_pool + spares
    spare_ips = {r["IP"] for (_, _, _, r) in spares}

    proxies = []
    names = []
    report = []
    for i, (score, speed, sess, r) in enumerate(rows, 1):
        try:
            o = parse_ovpn(r["OpenVPN_ConfigData_Base64"])
        except Exception as e:
            print("skip", r["HostName"], e, file=sys.stderr); continue
        if not o["server"] or not o["ca"]:
            print("skip incomplete", r["HostName"], file=sys.stderr); continue
        if not all(safe_token(o[k]) for k in ("server", "cipher", "auth")):
            print("skip unsafe yaml field", r["HostName"], file=sys.stderr)
            continue
        is_spare = r["IP"] in spare_ips
        v = verdicts.get(r["IP"])
        name = "%s%s-%02d-%s%s" % (tier_tag(v), country, i,
                                    node_name(country, r)[len(country) + 1:],
                                    "·备胎-已标记" if is_spare else "")
        names.append(name)
        report.append({"name": name, "host": r["HostName"], "ip": r["IP"], "score": score,
                       "speed_mbps": round(speed / 1e6), "sessions": sess,
                       "tier": "spare" if is_spare else "main",
                       "ip_flagged": (v["flagged"] if v else None),
                       "ip_check": ({"proxy": v["proxy"], "hosting": v["hosting"]} if v else None),
                       "server": o["server"], "port": o["port"], "proto": o["proto"]})
        p = []
        p.append('  - name: "%s"' % name)
        p.append("    type: openvpn")
        p.append("    server: %s" % o["server"])
        p.append("    port: %d" % o["port"])
        p.append("    proto: %s" % o["proto"])
        p.append("    udp: %s" % ("true" if o["proto"] == "udp" else "false"))
        p.append('    username: "vpn"')
        p.append('    password: "vpn"')
        p.append("    cipher: %s" % o["cipher"])
        # Only the node's own declared cipher: Mihomo 1.19.34 uses the
        # first data-ciphers entry, so listing GCM ahead of a CBC node's
        # cipher handshakes fine but blackholes all data traffic
        # (verified 2026-12-10: GCM-first = dial timeout, CBC = works).
        p.append("    data-ciphers: [%s]" % o["cipher"])
        p.append("    data-ciphers-fallback: %s" % o["cipher"])
        p.append("    auth: %s" % o["auth"])
        p.append('    comp-lzo: "no"')
        p.append("    ca: |")
        p.append(yq(o["ca"], 6))
        if o["cert"]:
            p.append("    cert: |")
            p.append(yq(o["cert"], 6))
        if o["key"]:
            p.append("    key: |")
            p.append(yq(o["key"], 6))
        proxies.append("\n".join(p))

    # Empty-pool fuse: never overwrite a good subscription with an empty one.
    if not names:
        print("ERROR: no usable %s nodes in this run; keeping previous %s untouched"
              % (country, out_path), file=sys.stderr)
        sys.exit(1)

    group_list = "\n".join('      - "%s"' % n for n in names)
    yaml = """mixed-port: 7890
allow-lan: false
mode: rule
log-level: info
ipv6: false
dns:
  enable: true
  listen: 127.0.0.1:1053
  ipv6: false
  enhanced-mode: redir-host
  nameserver:
    - https://8.8.8.8/dns-query#自动切换
    - https://1.1.1.1/dns-query#自动切换
  proxy-server-nameserver:
    - 223.5.5.5
    - 8.8.8.8
  default-nameserver:
    - 223.5.5.5

proxies:
%s

proxy-groups:
  - name: "自动切换"
    type: url-test
    url: "https://1.1.1.1/cdn-cgi/trace"
    expected-status: 200
    interval: 180
    tolerance: 80
    lazy: false
    proxies:
%s
  - name: "节点选择"
    type: select
    proxies:
      - "自动切换"
%s

rules:
  - MATCH,节点选择
""" % ("\n".join(proxies), group_list, group_list)

    tmp_out = "%s.tmp.%d" % (out_path, os.getpid())
    try:
        with open(tmp_out, "w") as f:
            f.write(yaml)
        os.replace(tmp_out, out_path)
    except Exception:
        try:
            os.unlink(tmp_out)
        except OSError:
            pass
        raise

    # Counts come from the report (nodes actually written), not the pool lists:
    # a node skipped during rendering must not inflate the reported numbers.
    main_ok = sum(1 for x in report if x["tier"] == "main")
    spare_ok = sum(1 for x in report if x["tier"] == "spare")
    print("nodes: %d (main %d, spares %d) -> %s"
          % (len(names), main_ok, spare_ok, out_path), file=sys.stderr)
    print(json.dumps(report, ensure_ascii=False), file=sys.stderr)
    summary = {
        "country": country,
        "out": out_path,
        "ip_check": {
            "sources": ["ip-api.com/batch (proxy/hosting)"],  # single source, see header comment
            "degraded": check_degraded,
            "candidates_checked": len(verdicts),
            "flagged_candidates": sum(1 for v in verdicts.values() if v and v["flagged"]),
            "proxy_candidates": sum(1 for v in verdicts.values() if v and v["proxy"] and not v["hosting"]),
            "unknown_candidates": sum(1 for v in verdicts.values() if v is None),
            "elapsed_sec": round(check_elapsed, 2),
        },
        "pool": {"main": main_ok, "spare_topped_up": spare_ok,
                 "total": len(names), "min_main": min_main, "top_n": top_n},
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
