# Homeline — 单入口、多国「家宽出口」模板

把一台 VPS 变成一个**多国家宽出口**：客户端只连**一个** VLESS + Reality 入口（一个端口、一条订阅），
按 UUID 分流到 🇯🇵 / 🇰🇷 / 🇺🇸 … 各国线路；每条线路优先走一个**粘住的 Docker 网关**（OpenVPN 熔断 +
iptables kill switch），后台再用 [VPN Gate](https://www.vpngate.net/) 志愿者节点预热一条**热备池**，
主线掉线时自动切到池子里已经验证过国家、`hosting=false` 的节点。

本目录是 2026-12-11 在 Database Mart 一台 NAT VPS 上实际跑通后的**去敏整理版**：
所有 IP、UUID、Reality 密钥、订阅 token、域名、密码都已替换为 `<占位符>`，可以直接照着部署，
但**不要**把填好的配置提交回任何公开仓库。

---

## 1. 架构

```
客户端 (Quantumult X / Shadowrocket / mihomo)
  │  vless://<UUID_JP|KR|US>@<VPS_IP>:<PUBLIC_INGRESS_PORT>
  │  VLESS + Reality，唯一公网端口，三国只差 UUID
  ▼
Xray 现有入站（tag = <EXISTING_INBOUND_TAG>，本模板只“追加”）
  │  routing: user=hl-jp@hub → out-hl-jp ；hl-kr@hub → out-hl-kr ；hl-us@hub → out-hl-us
  ▼
Mihomo（独立实例，127.0.0.1:21080 / 28084 / 28085 三个 SOCKS listener）
  │  <CC>-HOME = fallback [ <CC>-DOCKER-STICKY , <CC>-OVPN-POOL ]
  ▼                                        │
  ├── Docker 网关容器 vpngw-<cc>-gateway    │  OpenVPN 粘住一个节点
  │   iptables kill switch + pgrep 看门狗   │  （SOCKS 只绑 127.0.0.1:1108x）
  │                                        ▼
  └── <CC>-OVPN-POOL：url-test 热备池（refresh_pool.py 每 30 分钟重建、先验证再入池）
                                           │
                                           ▼
                                  VPN Gate 志愿者家宽出口
```

订阅（可选）：`subserver.py` 只在 `127.0.0.1:18099` 上、只在 `/<RANDOM_TOKEN>/sub` 路径返回
base64 订阅，其余路径一律 404；公网侧由你已有的反向代理 / Cloudflare Tunnel（例如
`https://<SUBSCRIBE_HOSTNAME>/<RANDOM_TOKEN>/sub`）转发，**不需要再开端口**。

关键设计取舍：

| 取舍 | 原因 |
|---|---|
| 单入口 + 按 user 分流 | 客户端只维护一个订阅；NAT VPS 通常只转发一两个端口 |
| Docker 粘住主线 + Mihomo 热备 | 主线要“稳定不变”（家宽画像、登录态），池子负责“掉了有人顶” |
| 池子节点**先连上再验证**才入池 | VPN Gate 列表里的国家/速度字段不可信，必须实测出口国家与 `hosting` |
| kill switch 在容器内做 | 任何时刻都不允许从 VPS 自己的 IP 出去（否则既暴露又“不家宽”） |
| Xray 只追加、不重写 | 入口上已有节点不能因为本次部署挂掉 |

---

## 2. 目录

```
homeline/
├── README.md
├── gateway/
│   ├── Dockerfile                  # alpine + openvpn + microsocks
│   ├── entrypoint.sh               # v2：iptables kill switch + pgrep 看门狗 + 数据面自检
│   ├── scan.sh                     # 在容器里逐条试 OpenVPN，挑一条可用主线
│   ├── fetch_candidates.py         # 从 VPN Gate 官方 API 取候选 .ovpn
│   └── setup-lines.sh.example      # 起 3 个 sticky 容器 + 写 homeline.env / docker_gws
├── mihomo/
│   ├── refresh_pool.py             # 候选抓取 → 握手探测 → 连上验证 → 生成 runtime.yaml → reload
│   ├── homeline.env.example        # 调参（已按“别触发反扫描”填好）
│   ├── docker_gws.local.json.example
│   ├── homeline-mihomo.service
│   └── homeline-refresh.service
├── xray/
│   └── xray-hub-relay.example.json # 只追加的 users / outbounds / routing 片段
└── subserver/
    ├── subserver.py                # 只读订阅服务（127.0.0.1:18099，随机 token 路径）
    └── homeline-sub.service
```

参考落盘位置（scripts 里都按这个写，换路径就同步改）：

```
/opt/homeline/gateway/            # 镜像构建上下文
/opt/homeline/<cc>/ovpn/          # 每国 client.ovpn + auth.txt + .env
/opt/homeline/subserver/          # subserver.py + sub.token + subscription.txt
/opt/mihomo-homeline/             # mihomo 二进制工作目录：runtime.yaml、homeline.env（600）
```

---

## 3. 前置条件

- Linux VPS，有 root / sudo；能装 Docker；`/dev/net/tun` 可用（`ls /dev/net/tun`）。
- 一个**已有的** Xray 入站（VLESS + Reality，TCP）可以追加用户；没有的话先建一个。
- Python 3.8+（只用标准库）、`curl`、`iptables`。
- **mihomo（Clash.Meta）需要带 `openvpn` 出站支持的构建**（参考版本：`Mihomo Meta v1.19.34`）。
  下载对应 `linux-amd64` 发行版放到 `/usr/local/bin/mihomo` 并 `chmod +x`。
- 公网端口：NAT VPS 通常只转发固定的几个端口。部署前先确认哪个公网端口对应 VM 的 443
  （本文统一写 `<PUBLIC_INGRESS_PORT>`）；**不要指望还能再开一个 HTTP 端口**，见第 6 节。

---

## 4. 快速开始

以下命令默认在仓库的 `homeline/` 目录里执行（下文用 `$REPO` 指代它）：

```bash
REPO=/path/to/main/homeline
cd "$REPO"
```

### 4.1 构建网关镜像

```bash
docker build -t homeline-gw:v2 gateway/
```

镜像很小（约 27 MB）：alpine + openvpn + microsocks（从源码编译）+ iptables。

### 4.2 每国挑一条能用的主线

```bash
CC=JP   # 对 KR / US 重复
install -d -m 700 /opt/homeline/scan-$CC
printf 'vpn\nvpn\n' > /opt/homeline/scan-$CC/auth.txt   # VPN Gate 公共登录
# 1) 取候选（TCP only；SoftEther 运营商网段默认跳过）
docker run --rm --dns 8.8.8.8 -v /opt/homeline/scan-$CC:/scan \
  -v "$REPO/gateway/fetch_candidates.py:/fetch_candidates.py:ro" homeline-gw:v2 \
  python3 /fetch_candidates.py $CC /scan 12 --tcp-only
# 2) 逐条试，第一条“连上 + 出口国家正确 + 不是本机 IP”的会被存成 working-<CC>.ovpn
docker run --rm --dns 8.8.8.8 --cap-add NET_ADMIN --device /dev/net/tun \
  -v /opt/homeline/scan-$CC:/scan -e VPSIP=<VPS_PUBLIC_IP> homeline-gw:v2 /scan.sh $CC
```

`scan.sh` 的输出会明确区分：`WORKING` / `WRONGCC` / `NOEXIT_OR_LEAK` / `NODNS`（容器没带
`--dns 8.8.8.8` 时的典型症状：按 IP 能通、按域名不通）/ `FAIL`。

### 4.3 起 sticky 网关容器

```bash
cp "$REPO/gateway/setup-lines.sh.example" /opt/homeline/setup-lines.sh
chmod +x /opt/homeline/setup-lines.sh && /opt/homeline/setup-lines.sh
```

它会：生成随机 SOCKS 账号写进 `homeline.env`（600）、写 `docker_gws.local.json`、
每国起一个 `vpngw-<cc>-gateway`，关键参数：

```
--dns 8.8.8.8 --memory 48m --cap-add NET_ADMIN --device /dev/net/tun
-p 127.0.0.1:1108x:1080      # SOCKS 只到回环，绝不对外
-v /opt/homeline/<cc>/ovpn:/vpn
```

### 4.4 Mihomo + 刷新守护进程

```bash
install -m 700 -d /opt/mihomo-homeline
cp "$REPO/mihomo/refresh_pool.py" /opt/mihomo-homeline/
cp "$REPO/mihomo/homeline.env.example" /opt/mihomo-homeline/homeline.env
chmod 600 /opt/mihomo-homeline/homeline.env && vi /opt/mihomo-homeline/homeline.env
cp "$REPO/mihomo/docker_gws.local.json.example" /opt/mihomo-homeline/docker_gws.local.json
chmod 600 /opt/mihomo-homeline/docker_gws.local.json

cd /opt/mihomo-homeline
python3 refresh_pool.py --dry-run   # 只抓、只探、只验证，不写文件；先看池子质量
python3 refresh_pool.py --init      # 生成 runtime.yaml（此时还没 reload）
python3 refresh_pool.py --once      # 生成 + reload + 预热组

# 装成服务
sudo cp "$REPO/mihomo/homeline-mihomo.service" "$REPO/mihomo/homeline-refresh.service" /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now homeline-mihomo homeline-refresh
ss -lnt | grep -E ':(21080|28084|28085|29090)\b'
```

### 4.5 把三国用户追加到现有 Xray 入站

按 `xray/xray-hub-relay.example.json` 的四步做：给现有入站加 tag → 追加 clients（每国一个
UUID，`email` 用来做路由 key）→ 追加 3 个指向 `127.0.0.1:2108x` 的 socks outbound →
在最上面追加 3 条 `inboundTag + user → outboundTag` 规则。

```bash
UUID_JP=$(xray uuid); UUID_KR=$(xray uuid); UUID_US=$(xray uuid)   # 自己生成，别用示例值
sudo cp /usr/local/etc/xray/config.json /usr/local/etc/xray/config.json.bak-$(date +%Y%m%d-%H%M%S)
# ...编辑...
sudo xray run -test -c /usr/local/etc/xray/config.json   # 必须 Configuration OK
sudo systemctl restart xray
```

重启后**先回归原有节点**（`curl` 三次 204 全过），再看新用户。

### 4.6 订阅（可选）

```bash
sudo install -m 700 -d /opt/homeline/subserver
sudo cp "$REPO/subserver/subserver.py" /opt/homeline/subserver/
# subscription.txt = 3 条 vless:// 明文；subscription.plain = 带名字的可读版
sudo bash -c 'openssl rand -hex 16 > /opt/homeline/subserver/sub.token && chmod 600 /opt/homeline/subserver/sub.token'
# 写入 subscription.txt / subscription.plain 后：
sudo cp "$REPO/subserver/homeline-sub.service" /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now homeline-sub
curl -s http://127.0.0.1:18099/        # 404
curl -s http://127.0.0.1:18099/$(sudo cat /opt/homeline/subserver/sub.token)/sub | base64 -d
```

公网侧建议用你**已有**的反向代理 / Tunnel 加一个 hostname，只加一条 ingress 规则，别改原有规则。

### 4.7 验收

```bash
# 本地：经每个 listener 各打三次
for p in 21080 28084 28085; do
  for i in 1 2 3; do curl -s -o /dev/null -w '%{http_code} ' -x socks5h://127.0.0.1:$p \
    --max-time 20 http://www.gstatic.com/generate_204; done; echo " <- port $p"
done
# 出口画像
curl -s -x socks5h://127.0.0.1:21080 https://ipinfo.io/json
curl -s -x socks5h://127.0.0.1:21080 'http://ip-api.com/json/?fields=countryCode,isp,as,hosting,proxy,mobile'

# 外部：用真实客户端经公网入口，三国各 3 次 204 + Cloudflare trace 的 loc/colo
```

---

## 5. 调参：宁可慢，也不要被机房黑洞

`homeline.env` 里的这几项不是随手填的，是踩过坑之后的值：

| 变量 | 值 | 作用 |
|---|---|---|
| `HOMELINE_REFRESH_INTERVAL` | `1800` | 正常 30 分钟重建一次池子 |
| `HOMELINE_SPARSE_INTERVAL` | `600` | 任一国家已验证备胎 < 2 时，10 分钟后再来 |
| `HOMELINE_HOT_STANDBY_DEPTH` | `6` | 每国最多保留 6 个已验证备胎 |
| `HOMELINE_PRECHECK_TOP` | `12` | 每国最多预检 12 个候选（= 候选上限） |
| `HOMELINE_PROBE_CONCURRENCY` | `4` | 握手探测并发 |
| `HOMELINE_VERIFY_CONCURRENCY` | `1` | 整条隧道验证并发（每条要拉一个 mihomo 实例） |

另外两个常量写死在代码里、同样服务于“别把机器打爆”：

- 探测带 `signal.alarm(90)`：VPN Gate API 被墙/黑洞时 `getaddrinfo` 没有超时，守护进程会永久卡住。
- 验证是一条一条来的：`ThreadPoolExecutor(max_workers=VERIFY_CONCURRENCY)`。

池子的组参数也是调过的：OVPN `url-test` → `interval: 10` / `tolerance: 50` / `lazy: false` /
`expected-status: 204`；国家 `fallback` → `interval: 8`。没验证过的节点不进池；
一国全空时 `<CC>-HOME` 里只剩 `REJECT`，**宁可断也不回落到 VPS 自己的 IP**。

---

## 6. Database Mart / NAT VPS 上的坑（实测）

1. **反扫描黑洞（最贵的一课）**
   一次按模板做的 ~64 并发、约 50 个境外 IP 的探测爆发之后，整机对几乎所有非 anycast 目的地的
   出网被黑洞了约 1 小时：`apple.com`、`142.250.0.1`、`13.107.42.12`、`185.199.108.133`、
   `104.16.0.1`、`www.vpngate.net`、所有节点端口全部超时，只有 `1.1.1.1` / `8.8.8.8` 这类可达。
   行为上高度吻合“机房反扫描/DDoS 保护只放行 DNS 类目的地”（推断，未证实）。
   **后果不止是池子**：入口是 REALITY、`dest=apple.com:443`，dest 不可达时 TLS 握手卡死，
   整个入口对**所有人**失效（连原有节点也不通）。这就是为什么并发必须压到 4/1、候选 12。
2. **容器 DNS**
   容器默认继承宿主/云元数据的 resolver（如 `169.254.169.254`），OpenVPN 接管 `0.0.0.0/1`+
   `128.0.0.0/1` 后该地址不可达 → 好节点被误判成 `NOEXIT_OR_LEAK`。
   **所有网关/扫描容器一律 `--dns 8.8.8.8`**，并写进 `setup-lines.sh`。
3. **NAT 端口就那几个**
   实测只转发了 `<PUBLIC_SSH_PORT>→22` 和 `<PUBLIC_INGRESS_PORT>→443`；
   在 VM 里监听 80/10085/10090 外部全不通（80 返回的是上游设备自己的 404）。
   → 订阅只能走已有隧道/反代，不要规划“再开个 HTTP 端口”。
4. **Xray 只能追加**
   给现有入站加 tag、加用户、加 outbound、加规则，**不动**原有 clients 与 direct outbound；
   `xray run -test` 出 `Configuration OK` 才 reload；reload 后立刻回归原节点。
5. **看门狗用 `pgrep`，不要用 pidfile**
   OpenVPN 退出时会删掉自己的 pidfile，`kill -0 $(cat pidfile)` 永远不触发（2026-10-21 实测 bug）。
6. **kill switch 的顺序**
   `iptables -P OUTPUT DROP` 之后再放行：`lo`、`tun+`、`ESTABLISHED,RELATED`、以及**只到 VPN
   remote IP:port 的 eth0 出向**。顺序错一条，要么容器起不来，要么漏流量。
7. **mihomo 的 openvpn 出站参数缺一不可**
   VPN Gate 的配置需要 `username/password`（公共 `vpn`/`vpn`）、`cipher: AES-128-CBC`、
   `data-ciphers` + `data-ciphers-fallback`、`auth: SHA1`、`comp-lzo: "no"`，以及从 API 配置里
   取出的 `ca`/`cert`/`key`。少一个就“能起不能连”，日志里只有一句超时。
8. **别重启正在工作的主线**
   出网故障期间重建网关容器大概率起不来。故障窗口内先别 `docker restart`。
9. **VPN Gate 是志愿者家宽，不是机场**
   没有 SLA，节点会掉、IP 会变；`ip-api` 的 `hosting=false` 不等于“高纯净”，实测日本线
   `proxy=true`。对外描述要保留这条边界。

---

## 7. 维护

```bash
# 状态
systemctl status xray homeline-mihomo homeline-refresh homeline-sub
docker ps --filter name=vpngw-
ss -lnt | grep -E ':(1108[0-9]|21080|28084|28085|29090|18099)\b'

# 某国主线卡住（确认出网正常再动）
docker restart vpngw-jp-gateway

# 强制重建热备池并 reload
systemctl restart homeline-refresh
journalctl -u homeline-refresh -n 30 --no-pager

# 看池子与备胎
grep -A8 'name: JP-HOME' /opt/mihomo-homeline/runtime.yaml

# 手动验证一条线
curl -s -o /dev/null -w '%{http_code}\n' -x socks5h://127.0.0.1:21080 http://www.gstatic.com/generate_204
```

排障顺序：容器里 `pgrep -x openvpn` 活着吗 → `curl -x socks5h://127.0.0.1:1108x`（带账号）
通不通 → Xray 侧 `out-hl-*` 的端口和 mihomo listener 对得上吗 → 客户端 UUID/`email` 是否
和 routing 规则一致。

---

## 8. 安全与边界

- 本仓库**只有模板与占位符**。真实 UUID、Reality 私钥/公钥、shortId、订阅 token、域名、
  网关 SOCKS 账号、节点 IP 一律不要提交；填好的 `homeline.env`、`docker_gws.local.json`、
  `runtime.yaml`、`subscription.*` 都按 600 留在机器上，并加进 `.gitignore`。
- `subserver.py` 的防护只有“随机 32 位 token 路径 + 只读 + 只监听回环”，它**不是**认证系统；
  拿到 URL 的人就能拿到订阅。需要更严就把 token 换掉或加一层反代鉴权。
- 客户端到入口是真实 TLS（REALITY）；入口到志愿者出口是明文 OpenVPN，出口方能看到你的流量
  元数据。敏感操作不要走这条线。
- 出口是别人的家宽，行为会算在对方 IP 上：不要跑扫描、爬虫、批量注册这类会被投诉的流量。

---

## 9. 参考

- VPN Gate 官方 API：`https://www.vpngate.net/api/iphone/`
- mihomo（Clash.Meta）发行版需带 `openvpn` 支持
- 候选抓取与端口扫描的排序思路参考 [vpnbox](https://github.com/sajadinmaker/vpnbox)（MIT）
