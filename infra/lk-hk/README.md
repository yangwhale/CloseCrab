# lk-hk —— LiveKit 专机

2026-12-12 起，LiveKit 的全部服务跑在这一台：SFU（`livekit-server`）、App 签票服务
（`cc-native-token`，代码在 `infra/native-token/`）、前面一层 Caddy。原来它们借住在
hk-jmp 上，hk-jmp 本职是 CC Pages，现在已经全部搬走。

## 设计约束

- **没有公网 IP。** 组织策略禁止 VM 带外网地址，所有入口都走负载均衡。
- **最小权限。** 服务账号 `sa-livekit` 只有 `roles/datastore.viewer`，并用 IAM 条件锁定
  `resource.name == "projects/<project>/databases/livekit"`。它读不到 bot 主库，主库里的
  渠道令牌和部署密钥都碰不到。房间名单由各 bot 的 `livekit_out` 自己写进 `livekit` 库
  （`closecrab/voice/livekit_registry.py`）。
- **bot 也走公网。** 跑 bot 的机器即使和这台有对等互联，也只用 `wss://live.higcp.com/native/lk`。
  本机 iptables 常驻丢弃 bot 机器那一侧的内网网段，防止 ICE 偷偷选上内网候选。

## 流量路径

| 流量 | 路径 |
|---|---|
| 信令（WebSocket）＋签票 | `https://live.higcp.com/native/*` → 经典外部 ALB 的路径规则 → backend service（HTTP，超时 86400 s）→ 非托管实例组 → 本机 Caddy :80 |
| UDP 媒体 50000–60000 | 区域静态 IP → 区域外部直通 NLB 转发规则（仅 UDP 50000–60000）→ 区域 UDP backend service → zonal NEG（`GCE_VM_IP`） |

整个 `live.higcp.com` 域名在 url-map 上有独立的 host rule，默认就指向这台，跟别的机器没有交集。

**Cloud Armor（`lk-armor`，挂在 ALB 的 backend service 上）**：只放 `/native/*`，并按 IP 限速每分钟 300 次（超出回 429），其余路径在 Google 边缘直接回 404，请求到不了本机。**故意不开 OWASP 预置规则**：信令请求的查询串里带着很长的 JWT，容易被误判，反而把 App 挡在外面。Cloud Armor 管不到 NLB 上的 UDP 媒体。

> 压测限速时不要从 Cloud NAT 后面的机器并发起几百条新连接：NAT 端口会先被打满，curl 返回 000，看起来像被拦了，其实是测试本身失败。要复用同一条连接、顺序发请求。

健康检查：ALB 那条打 `/healthz`（Caddy 直接回 ok），NLB 那条用 TCP 7880。

> 同一个实例组不能同时挂在 ALB 的 backend（`UTILIZATION`）和 NLB 的 backend 上，
> 报 balancing mode 不兼容。所以 NLB 那条改挂 `GCE_VM_IP` 类型的 NEG。

## 两处必须配对的设置

LiveKit 配置里 `use_external_ip: false`，`node_ip` 写 **NLB 的 IP**，这样候选地址报的是
NLB 的 IP。但 UDP socket 绑的是 0.0.0.0，回包源地址仍是内网 IP，出去会被 Cloud NAT
改写，客户端不认。所以还要加一条 SNAT，并用 netfilter-persistent 持久化：

```
iptables -t nat -A POSTROUTING -o ens4 -p udp --sport 50000:60000 -j SNAT --to-source <NLB IP>
```

缺了这一条，信令能通，媒体不通。2026-12-12 已实测：去掉 SNAT 就不通。

## 文件

- `Caddyfile` → `/etc/caddy/Caddyfile`。**不要写 `admin off`**，否则 `systemctl reload caddy`
  会静默失败：服务仍显示 active，新配置却没有生效。
- `livekit-server.service` → `/etc/systemd/system/`。配置 `/etc/livekit/config.yaml`（root 0600，
  里面有 API key，不进 git）。
- 签票服务用 `infra/native-token/install.sh lk-hk` 安装。

## 切换时踩过的坑

url-map 改完以后，全球生效要一两分钟。这段时间里新建的连接可能仍落在旧后端。
当时 jarvis 恰好在这个窗口里重连，连到了旧 SFU。等生效后重启一次就好了。
