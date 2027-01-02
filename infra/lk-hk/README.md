# lk-hk —— LiveKit 专机

2026-12-12 起，LiveKit 的全部服务跑在这一台：SFU（`livekit-server`）、App 签票服务
（`cc-native-token`，代码在 `infra/native-token/`）、前面一层 Caddy。原来它们借住在
hk-jmp 上，hk-jmp 本职是 CC Pages，现在已经全部搬走。

## 设计约束

- **没有公网 IP。** 组织策略禁止 VM 带外网地址，所有入口都走负载均衡。
- **最小权限。** 服务账号 `sa-livekit` 在项目级只有写日志/指标和 `roles/datastore.viewer`，后者用 IAM 条件锁定
  `resource.name == "projects/<project>/databases/livekit"`。它读不到 bot 主库，主库里的
  渠道令牌和部署密钥都碰不到。另外只在两个 LiveKit secret 上单独授了 `secretAccessor`（2026-12-30 起，见下）。房间名单由各 bot 的房间连接（`closecrab/livekit/room.py`）自己写进 `livekit` 库
  （`closecrab/livekit/registry.py`）。
- **bot 也走公网。** 跑 bot 的机器即使和这台有对等互联，也只用 `wss://live.higcp.com/native/lk`。
  本机 iptables 常驻丢弃 bot 机器那一侧的内网网段，防止 ICE 偷偷选上内网候选。

## 流量路径

| 流量 | 路径 |
|---|---|
| 信令（WebSocket）＋签票 | `https://live.higcp.com/native/*` → 经典外部 ALB 的路径规则 → backend service（HTTP，超时 86400 s）→ 非托管实例组 → 本机 Caddy :80 |
| UDP 媒体 50000–60000 | 区域静态 IP → 区域外部直通 NLB 转发规则（仅 UDP 50000–60000）→ 区域 UDP backend service → zonal NEG（`GCE_VM_IP`） |
| TURN/TLS 443（只放 TCP 443、封 UDP 的网络兜底，2026-12-31 起） | `turn.<域名>` → **另一个**全局静态 IP → 全局外部代理型 NLB（`EXTERNAL_MANAGED`，target SSL proxy，Certificate Manager 证书，在这里终结 TLS）→ TCP backend service（空闲超时 86400 s）→ zonal NEG（`GCE_VM_IP_PORT`，本机 5349）→ LiveKit 内置 TURN 收明文 TURN-over-TCP → 本机中继到 SFU 的 UDP 端口。详见下面「TURN/TLS on 443」 |

整个 `live.higcp.com` 域名在 url-map 上有独立的 host rule，默认就指向这台，跟别的机器没有交集。

**Cloud Armor（`lk-armor`，挂在 ALB 的 backend service 上）**：只放 `/native/*`，并按 IP 限速每分钟 300 次（超出回 429），其余路径在 Google 边缘直接回 404，请求到不了本机。**故意不开 OWASP 预置规则**：信令请求的查询串里带着很长的 JWT，容易被误判，反而把 App 挡在外面。Cloud Armor 管不到 NLB 上的 UDP 媒体。

> 压测限速时不要从 Cloud NAT 后面的机器并发起几百条新连接：NAT 端口会先被打满，curl 返回 000，看起来像被拦了，其实是测试本身失败。要复用同一条连接、顺序发请求。

健康检查：ALB 那条打 `/healthz`（Caddy 直接回 ok），NLB 那条用 TCP 7880，TURN 代理那条用 TCP 5349（全局健康检查，`--use-serving-port`）。

> 同一个实例组不能同时挂在 ALB 的 backend（`UTILIZATION`）和 NLB 的 backend 上，
> 报 balancing mode 不兼容。所以 NLB 那条改挂 `GCE_VM_IP` 类型的 NEG。

> **NLB 不增加延迟（2026-12-15 实测）**：同一客户端交替测「经 NLB」「VM 临时挂公网 IP 直连」「VPC 内网」三条路，
> 每 20 ms 一个小 UDP 包，RTT 下限、抖动、丢包都一样；本机 DNAT/SNAT 带来的处理时间在微秒级、测不出差别。
> 同一路径每换一个源端口 RTT 会跳一个台阶（约 4–5 ms 一档，谷歌骨干按五元组分流），比较时要多测几条流，别拿单条流下结论。

## 两处必须配对的设置

LiveKit 配置里 `use_external_ip: false`，`node_ip` 写 **NLB 的 IP**，这样候选地址报的是
NLB 的 IP。但 UDP socket 绑的是 0.0.0.0，回包源地址仍是内网 IP，出去会被 Cloud NAT
改写，客户端不认。所以还要加一条 SNAT，并用 netfilter-persistent 持久化：

```
iptables -t nat -A POSTROUTING -o ens4 -p udp --sport 50000:60000 -j SNAT --to-source <NLB IP>
```

缺了这一条，信令能通，媒体不通。2026-12-12 已实测：去掉 SNAT 就不通。

**`rtc.use_ice_lite: true`（2026-12-19 起）**：服务端只应答连通性检查、自己不再主动发。
我们这里 NLB 直通加 DNAT，永远是客户端先发包，所以官方「NAT 后面可能连不上」那条警告不适用；
设了 `node_ip` 本来也只报 NLB IP 这一个候选。实测闲置 App 连接保活包 1.91 → 0.98 个/秒（−49%），
bot 连接只 −12%（bot 静音时仍持续发约 4.7 个 RTP 包/秒，ICE lite 管不到）。
备份 `/etc/livekit/config.yaml.bak-icelite-20261219`，回滚 `/usr/local/sbin/lk-icelite-rollback.sh`。

> **重启 livekit-server 要等约 90 秒**：停服务时 LiveKit 等房间里的人走光，常驻房间永远走不光，
> systemd 等满默认 TimeoutStopSec（90 s）才强杀。这期间旧进程照常服务，客户端在强杀那一刻才断。

**光有 SNAT 还不够，入站必须配一条 DNAT**（2026-12-12 晚 tommy 连不上时查出来的）：

```
iptables -t nat -I PREROUTING -i ens4 -d <NLB IP> -p udp --dport 50000:60000 -j DNAT --to-destination <本机内网 IP>
```

原因：入站包目的地址是 NLB IP，在连接跟踪表里记成一条「客户端 → NLB IP:端口」的记录；
LiveKit 的回包从内网 IP 发出，被当成另一条新连接。SNAT 想把它改成 NLB IP:同一端口时，
跟入站那条撞了，内核只好**换一个源端口**（实测 53303 发出去变成 36229）。客户端收到的回包端口不对，ICE 失败。
谁先发包决定撞不撞：客户端的探测包先到就撞，服务器先发就不撞。所以手机、cc-tw 测着都通，
家里宽带上的 Mac（探测包发得又快又密）就一直连不上。加了 DNAT 以后，入站包先被改成发往内网 IP，
回包正好落在同一条连接跟踪记录里，原路改回 NLB IP 和原端口，两种先后顺序都对。
排查方法：在本机 `tcpdump -ni ens4 "src host <NLB IP> and udp"`，看回包的源端口是不是还在 50000–60000 里。

## TURN/TLS on 443（2026-12-31 起）

**给谁用**：App 在只放出站 TCP 443、封掉 UDP 的网络里（公司访客网、部分酒店/机场 Wi-Fi）。
UDP 能通的地方照旧走上面的 UDP 直连，ICE 优先选直连，TURN 只是兜底候选。

```
App ──TLS──► turn.<域名>:443 ──► 全局外部代理型 NLB（GFE，Certificate Manager 证书，TLS 在这里终结）
                                   │ 明文 TURN-over-TCP，来源 35.191.0.0/16、130.211.0.0/22
                                   ▼
                          lk-hk:5349  LiveKit 内置 TURN（external_tls: true）
                                   │ 中继 socket（UDP 30000–40000，绑 0.0.0.0）
                                   ▼ 发往 <NLB IP>:5xxxx（本机 local 路由）→ iptables OUTPUT DNAT → 本机内网 IP
                          SFU 的 UDP 端口（跟直连同一个 ICE 端口）
```

- **证书**：Certificate Manager 托管证书（Google Trust Services 签发），用 **DNS 授权**：Cloud DNS 里一条
  `_acme-challenge.turn.<域名>` CNAME 指向 Certificate Manager 给的地址。**自动续期，本机没有证书文件和私钥**，
  续期也不用重启 LiveKit（证书只在负载均衡上）。查状态：`gcloud certificate-manager certificates describe <证书名>`。
  证书 → 证书映射（certificate map）→ 挂在 target SSL proxy 上；SSL policy 跟信令 ALB 同一个（MODERN，最低 TLS 1.2）。
- **为什么不用 certbot / 本机证书**：Certificate Manager 托管证书导不出来，只能挂在负载均衡上，
  所以 TLS 必须在负载均衡终结，LiveKit 那边用 `external_tls: true` 收明文。换来的是续期全托管、本机零私钥。
- **为什么是代理型 NLB 而不是在直通 NLB 上加 TCP 443**：直通 NLB 不终结 TLS，挂不了托管证书。
  两条路用两个不同的 IP：直通 NLB 那个 IP 只管 UDP 媒体，跟以前一样。
- **LiveKit 配置**（`install.sh` 写进 `config.yaml` 的 `turn:` 段）：`enabled: true`、`domain: turn.<域名>`、
  `tls_port: 5349`、`external_tls: true`。`tls_port` 在 `external_tls` 下就是本机明文监听端口；
  **下发给客户端的地址 LiveKit 写死成 `turns:<domain>:443?transport=tcp`**（`roommanager.go` `iceServersForParticipant`），
  跟 `tls_port` 无关。没开 `udp_port`（UDP 能通就不需要 TURN）。
- **客户端不用配**：加入房间时 LiveKit 在 JoinResponse 的 `ice_servers` 里下发 TURN 地址和临时凭据
  （用户名 = base62(apiKey|参与者 ID|过期时间)，密码由 API secret 派生，默认 TTL 300 秒，只在首次 Allocate 时校验，
  之后的 Refresh 不看过期）。断线重连会拿新的。客户端想强制只走中继，把 ICE 策略设成 relay 即可，不用自己填 TURN 地址。
- **空闲超时**：代理型 NLB 的 backend service timeout ＝「两边都没数据多久就断」，默认 30 秒，这里设 86400 秒。
  正常 TURN 连接上一直有媒体和每几秒一次的 ICE 保活，碰不到这个上限；代价是公网扫描器开的空连接也会挂到超时才断（量很小）。
- **源 IP**：TURN 看到的客户端地址是 GFE 的地址（35.191.x / 130.211.x），不是真实客户端。没影响：每条 TURN
  分配按 TCP 五元组区分（每个客户端一条独立的 GFE→后端连接）；每用户分配上限按参与者 ID 算，不按 IP；
  客户端用的是中继候选，它自己的反射地址本来就不重要。代价只是日志里看不到真实来源（LiveKit 不解析 PROXY protocol，所以没开）。
- **本机要一条额外的 iptables**（`netfilter-persistent` 持久化，跟上面 SNAT/DNAT 同一个 `/etc/iptables/rules.v4`）：
  ```
  iptables -t nat -A OUTPUT -d <NLB IP> -p udp --dport 50000:60000 -j DNAT --to-destination <本机内网 IP>
  ```
  原因：客户端的对端候选是 `<NLB IP>:5xxxx`，TURN 中继按它发包。guest agent 给 NLB IP 加了 local 路由，包走回环，
  但 SFU 的 UDP socket 绑的是内网 IP（不是 0.0.0.0），不改目的地址就收不到。入站那条 DNAT 挂在 PREROUTING `-i ens4`，
  管不到本机自己发的包，所以要在 OUTPUT 再挂一条。TCP 5349 是 GFE 直接连本机内网 IP，不需要 DNAT/SNAT。
- **防火墙**：放行 35.191.0.0/16、130.211.0.0/22 → `livekit-media` 标签 tcp:5349（GFE 流量和健康检查都从这两段来，
  以官方「External proxy Network Load Balancer overview」的防火墙表为准）。不对 0.0.0.0/0 开任何 TCP 端口。
- **验证过（2026-12-31）**：一台出站只放 TCP 443 / DNS / 元数据服务器的测试机，默认策略和强制 relay 两次都能进房、
  双向收发数据包和音频；客户端 getStats 选中的本地候选是 `relay`、`relay_protocol = TLS`、
  url `turns:turn.<域名>:443?transport=tcp`；SFU 日志 `participant active` 里选中的对端候选是 `udp relay <NLB IP>:3xxxx related 35.191.x`。
- **排查**：`gcloud compute backend-services get-health <TURN backend> --global`；`openssl s_client -connect turn.<域名>:443 -servername turn.<域名>`
  看证书；本机 `ss -tn "( sport = :5349 )"` 看 GFE 连进来的连接。
- **回滚**：删掉 `config.yaml` 的 `turn:` 段（安装时的旧文件在 `/root/lk-install-backup/<时间>/`）→ 重启 livekit-server；
  再删转发规则 → target SSL proxy → backend service → NEG / 健康检查 → 证书映射条目 / 映射 / 证书 / DNS 授权 →
  两条 DNS 记录 → 全局 IP → 防火墙规则；OUTPUT 那条 DNAT 留着无害，要删就 `iptables -t nat -D OUTPUT ...` 后 `netfilter-persistent save`。

## 自给自足：密钥本机现拉（2026-12-30 起）

这台机器**不依赖任何别的机器**就能装、能起、能重启。两把密钥只在 Secret Manager 里，
启动时由本机服务账号自己去拿，渲染到 `/run`（tmpfs）；`/etc` 下没有明文密钥。

| 服务 | 启动前（`ExecStartPre=+`，root） | 渲染到（root 0600，tmpfs） | 服务怎么用 |
|---|---|---|---|
| `livekit-server` | `lk-render-secrets sfu` | `/run/livekit/keys.yaml` | `config.yaml` 里 `key_file:` 指向它（livekit-server 要求它 others 位为 0） |
| `cc-native-token` | `lk-render-secrets native` | `/run/cc-native-token/secrets.env` | 第二个 `EnvironmentFile`，systemd 以 root 读完再降权到 `ccnative` |
| `cc-native-token` | 同上（`reload` 时 `lk-render-secrets devices`） | `/run/cc-native-token/devices.json`（**root:ccnative 0640**） | 服务自己读设备表，SIGHUP / mtime 变化时重读，见下「按设备签发」 |

- **不敏感项放本机静态文件，不进 Secret Manager。** `/etc/livekit/render.conf`（root 0644）：
  项目、API key、两个 secret 名；`/etc/cc-native-token/token.env`（0644）：信令地址、兜底房间名单、监听地址。
  这样服务账号只需要两个 secret 的读权限，不用碰 Firestore 主库 —— 它本来就被锁死只能读 `livekit` 库。
- **读法**：元数据服务器（直接走 169.254.169.254，开机早期 DNS 可能还没好）拿令牌 → Secret Manager REST。
  只用标准库，机器上不用装 Google 的 Python 库。
- **读不到**：30 秒内每 3 秒重试；还不行就先删掉旧渲染文件、非零退出，服务起不来，
  `journalctl -u <服务>` 里有一行 `lk-render-secrets: 拿不到密钥…` 写明是哪个 secret、什么 HTTP 码。
  **不回退旧文件。** `Restart=always` 会接着每隔半分钟重试，网络或权限好了自己恢复。
- **停服务**：`RuntimeDirectory=` 让 systemd 把 `/run/livekit`、`/run/cc-native-token` 整个删掉。
- **轮换 native 密钥**：旧的那把放 `livekit-native-secret-previous`（可逗号分隔多把），签票服务一起认。
  ⚠️ 新建这个 secret 时**要同时给本机服务账号开 secretAccessor** —— 只有 secret 级授权的账号读一个
  不存在的 secret 拿到的是 403 而不是 404，渲染脚本分不清「不存在」和「没授权」，两者都按「不在轮换期」处理
  （日志里每次启动打一行提示）。改完重启签票服务即可（约 1 秒）。
- **换 API key**（不是 secret）：它在两处 —— Firestore `config/livekit.api_key`（bot 读）和本机 `render.conf`。
  本机这份用 `sudo infra/lk-hk/install.sh --api-key <新 key> --restart-sfu` 改。
  只换 secret 不用动本机：在 Secret Manager 加新版本，重启两个服务就读到 `latest`。

### 按设备签发（2027-01-01 起）

App 取票从「所有设备共用一把 `livekit-native-secret`」改成每台设备一把自己的密钥，能单独停用 / 轮换，日志看得出是哪台。
协议（App 要怎么改）见 `docs/livekit-cross-end-contract.md` §5i；代码在 `infra/native-token/token_server.py` 文件头。

- **设备表**：第三个 secret `livekit-native-devices`（`render.conf` 的 `CC_NATIVE_DEVICES_NAME` 可改名），JSON。
  由 cc-tw 上的 `scripts/native-devices.py` 维护（每次改动加一个新版本，旧版本保留，可 `rollback <版本号>`）。
- **渲染**：`lk-render-secrets native` 顺带把它渲染成 `/run/cc-native-token/devices.json`（**root:ccnative 0640**，服务自己读）；
  secret 不存在 / 没授权（403/404）⇒ 不写这个文件，签票服务只走旧共享密钥路径（带 `X-CC-Device` 的请求回 503）。
- **不重启生效**：`sudo systemctl reload cc-native-token` = `ExecReload` 先重渲设备表、再 SIGHUP，服务立刻重读，不断连。
  服务另外每 30 秒看一眼文件 mtime。重渲失败 ⇒ reload 报失败，服务沿用内存里那份；文件坏了 / 没了 ⇒ 同样沿用上一份（打日志）。
  ⚠️ 所以**停用设备要用 `disable`（写新版本）**，别靠删掉整个 secret —— 删了服务会沿用旧表。
- **停用的效果**：新请求立刻 403；**已签出的 LiveKit token 照旧有效到过期（`TOKEN_TTL` = 15 分钟），已连上的会话不会断**
  （token 只在进房时校验）。要立刻踢：
  ```
  sudo sh -c 'set -a; . /etc/cc-native-token/token.env; . /run/cc-native-token/secrets.env; set +a;
              exec python3 /opt/cc-native-token/token_server.py kick <设备 id> [--dry-run]'
  ```
  按参与者属性 `cc.device_id` 找人、调本机管理口 `RemoveParticipant`（Twirp 不对公网开，所以只能在本机跑）。
  App 理论上能改自己的属性，踢完再对一下签票日志里这台设备最近签的 identity。
  注意被踢的 App 会自己重连 —— 重连要重新取票，设备已停用就进不来了。
- **日志**：每次签票 `token issued room=… identity=… device=<id>|legacy key=<第几把>`；被拒 `设备取票被拒 device=… ：原因`；
  旧路径每次用到一条 WARNING `legacy native auth …`。看迁移进度：
  `journalctl -u cc-native-token --since -7d | grep -c 'legacy native auth'`
- **关旧路径**：所有 App 都配对、上面那条连续几天为 0 ⇒ `sudo infra/lk-hk/install.sh --legacy off`（写 `token.env` 的
  `CC_NATIVE_LEGACY=off` 并重启签票服务）；回滚 `--legacy on`。关之后 `livekit-native-secret` 的版本先 disable 不 destroy。
- **权限**（Chris 手动开，安装脚本不碰 IAM）：
  ```
  # 签票服务那台机器的服务账号：读设备表
  gcloud secrets add-iam-policy-binding livekit-native-devices --project <项目> \
    --member serviceAccount:<LiveKit 专机服务账号> --role roles/secretmanager.secretAccessor
  # 跑 native-devices.py 的身份（cc-tw 上的人 / 服务账号）：读 ＋ 加版本
  gcloud secrets add-iam-policy-binding livekit-native-devices --project <项目> \
    --member <user:… 或 serviceAccount:…> --role roles/secretmanager.secretAccessor
  gcloud secrets add-iam-policy-binding livekit-native-devices --project <项目> \
    --member <同上> --role roles/secretmanager.secretVersionAdder
  ```
  bot 的服务账号**不需要**这个 secret（bot 不验 App 的签名）。

### 新机器复用

1. 给这台机器的服务账号在三个 secret 上开读权限（设备表那个还没建可以先不开，见上「按设备签发」）：
   ```
   for s in livekit-api-secret livekit-native-secret livekit-native-devices; do
     gcloud secrets add-iam-policy-binding $s --project <项目> \
       --member serviceAccount:<服务账号> --role roles/secretmanager.secretAccessor
   done
   ```
   VM 的 access scope 要含 `cloud-platform`。
2. 在这台机器上跑安装脚本：
   ```
   sudo apt-get install -y git && git clone https://github.com/yangwhale/CloseCrab.git
   sudo CloseCrab/infra/lk-hk/install.sh --api-key <LiveKit API key> --node-ip <NLB IP>
   ```
   不想在机器上放 checkout，就在别处用 `infra/lk-hk/remote-install.sh <ssh 别名> [同样的选项]`：
   它只把这两个目录拷过去再在远端跑同一个脚本，**本机不读也不传任何密钥**。

脚本幂等：预检读得到密钥才动手；`render.conf` / 旧 `token.env` / 旧 `config.yaml` 的 `keys:` 段里能找到 API key
就沿用；已有 `config.yaml` 只做「去掉 `keys:` 段、加 `key_file`」的迁移（旧文件备份到 `/root/lk-install-backup/<时间>/`，
**含明文密钥，验证完删掉**），不覆盖别的行。签票服务有变化就重启（约 1 秒）；SFU 有变化时**默认不重启**
（排空要 90 秒），加 `--restart-sfu` 才重启。

这两步只管密钥、两项服务和 SFU 配置（含 `turn:` 段，`--turn-domain` / `--turn-port` / `--no-turn`；已有配置没有
`turn:` 段时会备份后追加，已有的不覆盖）。网络那一层（负载均衡、NLB、TURN 代理和证书、本机 iptables SNAT/DNAT、Caddy）
照上面各节单独配，安装脚本不碰。

## 文件

- `install.sh` —— 本机一键安装（见上）；`remote-install.sh` —— 从别的机器推过来跑它的薄壳。
- `lk-render-secrets` → `/usr/local/sbin/`。启动时现拉密钥的渲染脚本；`--check` 只读一遍不写文件。
- `livekit-server.service` → `/etc/systemd/system/`。
- `config.yaml.tmpl` → `/etc/livekit/config.yaml`（root 0600）。只在本机还没有这个文件时渲染（`__TURN_BLOCK__` 换成 `turn:` 段）；不含密钥。
- `Caddyfile` → `/etc/caddy/Caddyfile`。**不要写 `admin off`**，否则 `systemctl reload caddy`
  会静默失败：服务仍显示 active，新配置却没有生效。
- 签票服务的代码和 unit 在 `infra/native-token/`，由同一个 `install.sh` 装。

## 切换时踩过的坑

url-map 改完以后，全球生效要一两分钟。这段时间里新建的连接可能仍落在旧后端。
当时 jarvis 恰好在这个窗口里重连，连到了旧 SFU。等生效后重启一次就好了。
