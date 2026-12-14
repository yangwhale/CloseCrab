# 回复语音：流水线合成 ＋ App 本地播放（2026-12-14）

## 现状（为什么在排队）

`stream_speak_text` 把回复放进 `_speak_queue`，**单个 consumer** 逐条 `_do_speak`：
合成（Gemini 分批，失败回退 Qwen3）→ 边合成边喂统一播放器 → `wait_playout` 等**播完**才取下一条。
所以第 N 段的合成要等第 N-1 段**播完**才开始；完整音频（`cc.reply-audio`）也只在本段合成完时才推。
12-14 15:30 一段 TTS 卡了 258 秒，后面所有段的合成、推送都被压住。

## 改法

1. **合成和播放拆开**（`closecrab/voice/tts_pipeline.py`）：回复一入队就建一个合成任务，
   最多同时 2 段（按入队顺序拿名额，避免 Gemini 限流）。每段有**卡死超时**（20 秒没新音频）和总时限，
   超时 / 失败只废这一段（记「无语音」），后面照常。
2. **合成完就推完整音频**到 App（`cc.reply-audio`，带 `seq` / `pre=1`）。新 App 写盘后回一个
   RPC `cc.reply.got {fid}`。
3. **播放仍由服务端那个串行 consumer 定顺序**（Chris 17:26 拍板：「当前要播的这一段，用直播流以最快速度发出去」）：
   轮到某段时——
   - 房间里**每个** App 都回过 `got`（文件确实在它本地）→ 发 `cc.reply.turn {mode:"local"}`，
     LiveKit 这一路**不推流**，App 播本地文件；服务端等 App 回 `cc.reply.done`（上限＝时长＋15 秒）再轮下一段。
   - 否则（还在合成 / 有老 App / 没回 got）→ `mode:"live"`，照旧**边合成边推流**（直接读合成任务的块）。
   - 合成失败 → `mode:"none"`，跳过。
   Discord / Zello 不受影响：它们照旧实时播（统一播放器）。
4. **暂停**（2026-12-14 晚补，Chris 21:51：直播途中完整音频到了、切到本地以后暂停不住）：
   App 暂停时只要服务端也在管这段，就发 `cc.playback.pause {fid}`（继续发 `resume {fid}`）。服务端只在播放器正放着
   这段时才动播放器，另记下「哪台 App 停着这段」：`wait_local_done` 停着的时间不算进「时长＋15 秒」；
   `wait_playout` 暂停时接着等、**不再放行下一条**（原来放行后下一段立刻开播、把停着的段顶掉）。App 侧规则在
   agent-starter-swift `CCPlaybackRules`。
5. **打断**（新一轮输入 / 「停」）：取消所有合成任务、清队列、停播放器，再发 `cc.reply.stop`，
   App 停掉本地队列播放并丢掉排着的段。

## 协议变化（全部是加法）

| 方向 | 名字 | 内容 |
|---|---|---|
| bot→App 字节流 | `cc.reply-audio`（老的） | attributes 新增 `seq`、`pre`（`"1"`＝提前推、还没轮到播） |
| bot→App 数据包 | `cc.reply.turn`（新） | `{v:1, fid, seq, mode:"local"\|"live"\|"none"}`，轮到这一段时发 |
| bot→App 数据包 | `cc.reply.stop`（新） | `{v:1, seq}`：打断，`seq` 及以前的段都作废 |
| App→bot RPC | `cc.reply.got`（新） | `{fid}`：完整音频已写盘 |
| App→bot RPC | `cc.reply.done`（新） | `{fid}`：这段本地播完 / 放弃 |

## 兼容

能力靠 `cc.reply.got` 隐式协商：老 App 不回 got ⇒ 服务端永远走 `live`，跟原来一样
（只是后面的段合成得更早、文件到得更早）。房间里新老 App 同时在 ⇒ `live`。
新 App 遇上老服务端：收不到 `cc.reply.turn`，就是原来的直播行为。

## 首字延迟

第一段（以及任何轮到时还没合成完的段）**照旧边合成边推流**，首字延迟不变（约 0.6 秒）。
后面的段本地播放，段与段之间的空档反而更短（不用等下一段合成）。
